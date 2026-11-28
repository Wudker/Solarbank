/*
 * Solarbank Rev.A - experimental MPPT data logger.
 * This is NOT a general-purpose Li-ion charging controller.
 * Keep the original charger/protection circuitry in place.
 * Debug output: OpenOCD-compatible RTT over SWD (no UART pin needed).
 */

#include "main.h"
#include "mppt_demo.h"
#include "mcp401x.h"
#include "INA219.h"
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

extern ADC_HandleTypeDef hadc1;
extern I2C_HandleTypeDef hi2c1;

/* MCP4018 in the TP4056 PROG circuit on Solarbank Rev.A. */
#define DEMO_CODE_MIN        63
#define DEMO_CODE_MAX       127
#define DEMO_CODE_INITIAL    95
#define SCAN_STEP             4
#define RUN_SAMPLES          60U
#define PERIOD_MS          1000U
#define SESSION_MS      1200000U
#define LINK_TIMEOUT_MS   12000U
#define RETRY_MS          10000U
#define PV_START_MV        3000U
#define PV_MAX_MV         18000U
#define BAT_MIN_MV         3200U
#define BAT_MAX_MV         4150U
#define SHUNT_MOHM           50   /* R31 = 0.05 ohm. R100 modules require 100. */
#define MIN_CURRENT_UA     1000
#define REVERSE_UA        -1000

/* ----- Small RTT output compatible with OpenOCD ----- */
#define DEMO_RTT_CAPACITY          2048U

typedef struct
{
  const char *name;
  char *buffer;
  uint32_t size;
  volatile uint32_t write_offset;
  volatile uint32_t read_offset;
  uint32_t flags;
} RttChannel;

typedef struct
{
  char id[16];
  uint32_t up_count;
  uint32_t down_count;
  RttChannel up[1];
  RttChannel down[1];
} DemoRttControl;

static char command_bytes[64];
static char demo_rtt_bytes[DEMO_RTT_CAPACITY];
__attribute__((used)) static DemoRttControl demo_rtt_control = {
  "SEGGER RTT", 1U, 1U,
  {{"MPPT", demo_rtt_bytes, DEMO_RTT_CAPACITY, 0U, 0U, 0U}},
  {{"Commands", command_bytes, sizeof(command_bytes), 0U, 0U, 0U}}
};
static uint32_t demo_log_dropped = 0;

/* Complete-line, nonblocking logging; drops a row if the host is too slow. */
static void demo_log(const char *line)
{
  RttChannel *up = &demo_rtt_control.up[0];
  uint32_t bytes = (uint32_t)strlen(line);
  uint32_t wr = up->write_offset;
  uint32_t rd = up->read_offset;
  uint32_t used = (wr >= rd) ? (wr - rd) : (up->size - rd + wr);
  uint32_t free_bytes = up->size - used - 1U;

  if (bytes + 2U > free_bytes)
  {
    demo_log_dropped++;
    return;
  }

  for (uint32_t i = 0; i < bytes; ++i)
  {
    up->buffer[wr++] = line[i];
    if (wr == up->size) wr = 0U;
  }
  up->buffer[wr++] = '\n';
  if (wr == up->size) wr = 0U;
  __DMB();
  up->write_offset = wr;
}

typedef enum { IDLE, WAIT, PROBE, BEFORE, RUN, AFTER } Phase;
static const char *const phase_name[] = {"IDLE","WAIT","PROBE","BEFORE","RUN","AFTER"};
static const uint8_t steps[] = {1, 2, 4, 8, 8, 4, 2, 1};
static Phase phase = IDLE;
static const char *fault_reason;
static uint32_t started, last_tick, last_contact, last_attempt;
static uint8_t trial, sample, weak_count, scan_good;
static uint16_t attempt;
static uint8_t demo_code = DEMO_CODE_INITIAL;
static int8_t direction;
static int32_t previous_uw;

typedef struct
{
  uint16_t battery_mv, bus_mv, pv_mv;
  int32_t shunt_uv, current_ua, power_uw;
} Measurement;

static void demo_panel(bool enabled)
{
  /* PCB Rev.A: PA3 low = PV connected; PA3 high = PV disconnected. */
  HAL_GPIO_WritePin(Fotopanel_enable_GPIO_Port, Fotopanel_enable_Pin,
                    enabled ? GPIO_PIN_RESET : GPIO_PIN_SET);
}

static bool demo_read_ina(uint8_t reg, uint16_t *value)
{
  uint8_t bytes[2];
  if (HAL_I2C_Mem_Read(&hi2c1, ((uint16_t)INA219_ADDRESS << 1), reg,
                       I2C_MEMADD_SIZE_8BIT, bytes, 2U, 100U) != HAL_OK)
  {
    return false;
  }
  *value = (uint16_t)(((uint16_t)bytes[0] << 8) | bytes[1]);
  return true;
}

static bool demo_write_ina(uint8_t reg, uint16_t value)
{
  uint8_t bytes[2] = {(uint8_t)(value >> 8), (uint8_t)value};
  return HAL_I2C_Mem_Write(&hi2c1, ((uint16_t)INA219_ADDRESS << 1), reg,
                           I2C_MEMADD_SIZE_8BIT, bytes, 2U, 100U) == HAL_OK;
}

static bool demo_measure_battery(uint16_t *battery_mv)
{
  if (HAL_ADC_Start(&hadc1) != HAL_OK) return false;
  if (HAL_ADC_PollForConversion(&hadc1, 100U) != HAL_OK)
  {
    (void)HAL_ADC_Stop(&hadc1);
    return false;
  }
  uint32_t adc = HAL_ADC_GetValue(&hadc1);
  if (HAL_ADC_Stop(&hadc1) != HAL_OK) return false;
  /* PA0 divider R12=220k, R13=330k, VREF assumed 3300mV. */
  *battery_mv = (uint16_t)((adc * 5500U + 2047U) / 4095U);
  return true;
}

static bool demo_set_code(uint8_t code)
{
  uint8_t readback = 0U;
  if (code < DEMO_CODE_MIN || code > DEMO_CODE_MAX) return false;
  if (HAL_I2C_Master_Transmit(&hi2c1, MCP401XADDR, &code, 1U, 100U) != HAL_OK)
  {
    return false;
  }
  if (Read_step_I2C(&readback) != HAL_OK || (readback & 0x7FU) != code)
  {
    return false;
  }
  demo_code = code;
  return true;
}

static uint16_t demo_nominal_ohm(uint8_t code)
{
  return (uint16_t)(Rw + (((uint32_t)MAXRESISTANCE * code + MAXSTEP / 2U) / MAXSTEP));
}

/* Read the physical shunt register. This avoids rounding the current to mA. */
static const char *measure(Measurement *m)
{
  uint16_t bus, shunt;
  if (!demo_measure_battery(&m->battery_mv)) return "BAT_ADC";
  if (m->battery_mv < BAT_MIN_MV || m->battery_mv > BAT_MAX_MV) return "BAT_RANGE";
  if (!demo_read_ina(INA219_REG_BUSVOLTAGE, &bus) ||
      !demo_read_ina(INA219_REG_SHUNTVOLTAGE, &shunt)) return "INA_READ";
  m->shunt_uv = (int32_t)(int16_t)shunt * 10;
  m->bus_mv = (uint16_t)((bus >> 3) * 4U);
  if ((bus & 1U) || m->shunt_uv >= 39990 || m->shunt_uv <= -39990) return "INA_RANGE";
  int32_t source_uv = (int32_t)m->bus_mv * 1000 + m->shunt_uv;
  m->pv_mv = source_uv > 0 ? (uint16_t)((source_uv + 500) / 1000) : 0;
  if (m->pv_mv >= PV_MAX_MV || m->bus_mv >= PV_MAX_MV) return "PV_LIMIT";
  m->current_ua = m->shunt_uv * 1000 / SHUNT_MOHM;
  m->power_uw = (int32_t)((int64_t)source_uv * m->current_ua / 1000000);
  if (phase != WAIT && m->current_ua <= REVERSE_UA) return "REVERSE_CURRENT";
  return NULL;
}

static void log_row(const Measurement *m, uint32_t now)
{
  char line[168];
  (void)snprintf(line, sizeof(line),
    "%lu,%s,%u,%u,%u,%u,%u,%u,%u,%ld,%u,%ld,%ld,%u,%lu",
    (unsigned long)(now - started), phase_name[phase], (unsigned)(trial + 1U),
    (unsigned)attempt, (unsigned)steps[trial], (unsigned)sample + 1U,
    (unsigned)demo_code, (unsigned)demo_nominal_ohm(demo_code), (unsigned)m->bus_mv,
    (long)m->shunt_uv, (unsigned)m->pv_mv, (long)m->current_ua,
    (long)m->power_uw, (unsigned)m->battery_mv, (unsigned long)demo_log_dropped);
  demo_log(line);
}

static void finish(const char *reason)
{
  demo_panel(false);
  phase = IDLE;
  char line[96];
  (void)snprintf(line, sizeof(line), "#END,%s,%lu", reason, (unsigned long)demo_log_dropped);
  demo_log(line);
}

static void fault(const char *reason)
{
  fault_reason = reason;
  HAL_GPIO_WritePin(LED_status_red_GPIO_Port, LED_status_red_Pin, GPIO_PIN_SET);
  finish(reason);
}

static bool set_code(uint8_t code)
{
  if (demo_set_code(code)) return true;
  fault("MCP_WRITE_READBACK");
  return false;
}

void MPPT_Demo_Init(void)
{
  demo_panel(false);
  const uint16_t config = INA219_CONFIG_BVOLTAGERANGE_32V | INA219_CONFIG_GAIN_1_40MV |
    INA219_CONFIG_BADCRES_12BIT_32S_17MS | INA219_CONFIG_SADCRES_12BIT_32S_17MS |
    INA219_CONFIG_MODE_SANDBVOLT_CONTINUOUS;
  uint16_t readback;
  if (!demo_write_ina(INA219_REG_CONFIG, config) ||
      !demo_read_ina(INA219_REG_CONFIG, &readback) || readback != config)
  {
    fault("INA_CONFIG");
    return;
  }
  (void)set_code(DEMO_CODE_INITIAL);
}

static void handle_commands(uint32_t now)
{
  RttChannel *down = &demo_rtt_control.down[0];
  while (down->read_offset != down->write_offset)
  {
    uint32_t index = down->read_offset;
    __DMB();
    char cmd = ((volatile char *)down->buffer)[index];
    __DMB();
    down->read_offset = (index + 1U) % down->size;
    if (cmd == '?')
    {
      if (fault_reason)
      {
        char line[80];
        (void)snprintf(line, sizeof(line), "#MPPT2,FAULT,%s", fault_reason);
        demo_log(line);
      }
      else demo_log(phase == IDLE ? "#MPPT2,IDLE" : "#MPPT2,BUSY");
    }
    else if (cmd == 'S' && phase == IDLE && !fault_reason)
    {
      trial = 0; attempt = 0; sample = 0; weak_count = 0;
      demo_log_dropped = 0;
      started = last_contact = now;
      last_tick = now - PERIOD_MS;
      last_attempt = now - RETRY_MS;
      phase = WAIT;
      demo_log("#BEGIN,MPPT2");
      demo_log("time_ms,phase,trial,attempt,step,sample,code,ohm,bus_mv,shunt_uv,pv_mv,current_ua,power_uw,battery_mv,lost");
    }
    else if (cmd == 'K') last_contact = now;
    else if (cmd == 'X' && phase != IDLE) finish("STOP");
  }
}

static void wait_for_light(uint32_t now)
{
  demo_panel(false);
  phase = WAIT;
  sample = weak_count = 0;
  last_attempt = now;
  demo_log("#RETRY,WEAK_INPUT");
}

static void begin_phase(Phase next, uint8_t code)
{
  if (!set_code(code)) return;
  sample = weak_count = scan_good = 0;
  phase = next;
}

static void advance_run(const Measurement *m)
{
  if (sample >= RUN_SAMPLES)
  {
    begin_phase(AFTER, DEMO_CODE_MAX);
    return;
  }
  /* At least 0.5 mW, or the power equivalent of one raw shunt LSB. */
  int32_t band_uw = (int32_t)m->pv_mv * 10 / SHUNT_MOHM;
  if (band_uw < 500) band_uw = 500;
  if (sample > 1U && m->power_uw - previous_uw < -band_uw) direction = -direction;
  int next = demo_code + direction * steps[trial];
  if (next < DEMO_CODE_MIN || next > DEMO_CODE_MAX)
  {
    direction = -direction;
    next = demo_code + direction * steps[trial];
  }
  previous_uw = m->power_uw;
  (void)set_code((uint8_t)next);
}

void MPPT_Demo_Task(void)
{
  uint32_t now = HAL_GetTick();
  handle_commands(now);
  if (phase == IDLE) return;
  if (now - started >= SESSION_MS) { finish("TIME_LIMIT"); return; }
  if (now - last_contact >= LINK_TIMEOUT_MS) { finish("HOST_LOST"); return; }
  if (HAL_GPIO_ReadPin(USB_input_GPIO_Port, USB_input_Pin) == GPIO_PIN_RESET)
  {
    fault("USB_DETECTED");
    return;
  }
  if (now - last_tick < PERIOD_MS) return;
  last_tick = now;
  Measurement m = {0};
  const char *error = measure(&m);
  if (error)
  {
    char line[100];
    (void)snprintf(line, sizeof(line), "#DIAG,%s,battery_mv=%u,bus_mv=%u,shunt_uv=%ld",
                   error, (unsigned)m.battery_mv, (unsigned)m.bus_mv, (long)m.shunt_uv);
    demo_log(line);
    fault(error);
    return;
  }
  log_row(&m, now);

  if (phase == WAIT)
  {
    if (m.pv_mv >= PV_START_MV && now - last_attempt >= RETRY_MS)
    {
      ++attempt;
      begin_phase(PROBE, DEMO_CODE_INITIAL);
      if (phase == PROBE) demo_panel(true);
    }
    return;
  }

  ++sample;
  bool signal = m.pv_mv >= PV_START_MV && m.current_ua >= MIN_CURRENT_UA;
  if (phase == PROBE)
  {
    if (!signal) { wait_for_light(now); return; }
    if (sample == 3U) begin_phase(BEFORE, DEMO_CODE_MIN);
    return;
  }

  if (phase == RUN)
  {
    weak_count = signal ? 0U : weak_count + 1U;
    if (weak_count >= 3U) wait_for_light(now);
    else advance_run(&m);
    return;
  }

  /* A few collapsed operating points may belong to a genuine sweep. */
  if (signal) ++scan_good;
  bool scan_end = (phase == BEFORE && demo_code == DEMO_CODE_MAX) ||
                  (phase == AFTER && demo_code == DEMO_CODE_MIN);
  if (scan_end && scan_good < 3U) { wait_for_light(now); return; }
  if (phase == BEFORE)
  {
    if (demo_code < DEMO_CODE_MAX) (void)set_code(demo_code + SCAN_STEP);
    else { direction = 1; begin_phase(RUN, DEMO_CODE_INITIAL); }
    return;
  }
  if (demo_code > DEMO_CODE_MIN)
  {
    (void)set_code(demo_code - SCAN_STEP);
    return;
  }
  char line[64];
  (void)snprintf(line, sizeof(line), "#TRIAL_OK,%u,%u", (unsigned)(trial + 1), (unsigned)attempt);
  demo_log(line);
  if (++trial == sizeof(steps) / sizeof(steps[0])) { finish("DONE"); return; }
  attempt = 1;
  begin_phase(BEFORE, DEMO_CODE_MIN);
}
