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

/* Hardware limits: MCP4018-10k in the TP4056 PROG circuit.
 * Codes 63..127 correspond approximately to 5.0..10.1 kohm.
 * DO NOT sweep to code 0: that could demand excessive charge current.
 */
#define DEMO_CODE_MIN                63
#define DEMO_CODE_MAX               127
#define DEMO_CODE_INITIAL           95
#define DEMO_SCAN_STEP               4U
#define DEMO_SAMPLE_INTERVAL_MS   1000U
#define DEMO_RUN_SAMPLES            60U
#define DEMO_POWER_DEADBAND_MW        2L
#define DEMO_PANEL_START_MV       3000U
#define DEMO_PANEL_MIN_MV         3000U
#define DEMO_PANEL_MAX_MV        23000U
#define DEMO_BATTERY_MIN_MV       3200U
#define DEMO_BATTERY_MAX_MV       4150U
#define DEMO_RETRY_MS             5000U

/* Keep USB priority: charging from USB and panel simultaneously is NOT tested. */
#define DEMO_RESPECT_USB_DETECT       1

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
} DemoRttUp;

typedef struct
{
  char id[16];
  uint32_t up_count;
  uint32_t down_count;
  DemoRttUp up[1];
} DemoRttControl;

static char demo_rtt_bytes[DEMO_RTT_CAPACITY];
__attribute__((used)) static DemoRttControl demo_rtt_control = {
  "SEGGER RTT", 1U, 0U,
  {{"MPPT", demo_rtt_bytes, DEMO_RTT_CAPACITY, 0U, 0U, 0U}}
};
static uint32_t demo_log_dropped = 0;

/* Complete-line, nonblocking logging; drops a row if the host is too slow. */
static void demo_log(const char *line)
{
  DemoRttUp *up = &demo_rtt_control.up[0];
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

/* ----- Experiment: a sweep, then four independent P&O runs ----- */
typedef enum { DEMO_WAIT, DEMO_SCAN, DEMO_RUN, DEMO_DONE, DEMO_FAULT } DemoState;
static const uint8_t demo_steps[] = {1U, 2U, 4U, 8U};
static DemoState demo_state = DEMO_WAIT;
static uint8_t demo_code = DEMO_CODE_INITIAL;
static uint8_t demo_step_index = 0U;
static int8_t demo_direction = 1;
static uint16_t demo_sample_count = 0U;
static bool demo_previous_valid = false;
static int32_t demo_previous_power_mw = 0;
static int32_t demo_scan_best_power_mw = -1;
static uint8_t demo_scan_best_code = DEMO_CODE_INITIAL;
static uint32_t demo_last_tick = 0U;
static uint32_t demo_last_attempt = 0U;
static uint8_t demo_low_voltage_count = 0U;

static void demo_panel(bool enabled)
{
  /* PCB Rev.A: PA3 low = PV connected; PA3 high = PV disconnected. */
  HAL_GPIO_WritePin(Fotopanel_enable_GPIO_Port, Fotopanel_enable_Pin,
                    enabled ? GPIO_PIN_RESET : GPIO_PIN_SET);
}

static void demo_fault(const char *reason)
{
  if (demo_state == DEMO_FAULT) return;
  demo_panel(false);
  demo_state = DEMO_FAULT;
  HAL_GPIO_WritePin(LED_status_red_GPIO_Port, LED_status_red_Pin, GPIO_PIN_SET);
  char msg[96];
  (void)snprintf(msg, sizeof(msg), "#FAULT,%lu,%s",
                 (unsigned long)HAL_GetTick(), reason);
  demo_log(msg);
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

static bool demo_measure_panel(uint16_t *panel_mv, int32_t *current_centi_ma,
                               int32_t *power_mw)
{
  uint16_t bus, current;
  if (!demo_read_ina(INA219_REG_BUSVOLTAGE, &bus) ||
      !demo_read_ina(INA219_REG_CURRENT, &current)) return false;
  /* Bit 0 = math overflow. Bus voltage has 4mV resolution. */
  if (bus & 1U) return false;
  *panel_mv = (uint16_t)((bus >> 3) * 4U);
  /* R31=0.05 ohm, calibration=16384 => 50uA/LSB = 0.05mA/LSB. */
  *current_centi_ma = (int32_t)(int16_t)current * 5L;
  *power_mw = ((int32_t)*panel_mv * *current_centi_ma) / 100000L;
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

static void demo_csv(const char *phase, uint8_t next_code, int8_t direction,
                     int32_t delta_mw, uint16_t panel_mv,
                     int32_t current_centi_ma, int32_t power_mw, uint16_t battery_mv)
{
  char line[175];
  uint8_t run = (demo_state == DEMO_RUN) ? (uint8_t)(demo_step_index + 1U) : 0U;
  uint8_t step = (demo_state == DEMO_RUN) ? demo_steps[demo_step_index] : 0U;
  (void)snprintf(line, sizeof(line),
                 "%lu,%s,%u,%u,%u,%u,%u,%ld,%ld,%ld,%u,%d,%u,%lu",
                 (unsigned long)HAL_GetTick(), phase, (unsigned)run,
                 (unsigned)step, (unsigned)demo_code,
                 (unsigned)demo_nominal_ohm(demo_code),
                 (unsigned)panel_mv, (long)current_centi_ma,
                 (long)power_mw, (long)delta_mw, (unsigned)next_code,
                 (int)direction, (unsigned)battery_mv,
                 (unsigned long)demo_log_dropped);
  demo_log(line);
}

static void demo_begin_run(void)
{
  demo_state = DEMO_RUN;
  demo_direction = 1;
  demo_previous_valid = false;
  demo_previous_power_mw = 0;
  demo_sample_count = 0;
  if (!demo_set_code(DEMO_CODE_INITIAL))
  {
    demo_fault("MCP_SET_RUN");
    return;
  }
  char msg[96];
  (void)snprintf(msg, sizeof(msg), "#RUN_START,%lu,run=%u,step=%u,initial=%u",
                 (unsigned long)HAL_GetTick(),
                 (unsigned)(demo_step_index + 1U),
                 (unsigned)demo_steps[demo_step_index],
                 (unsigned)DEMO_CODE_INITIAL);
  demo_log(msg);
}

static void demo_begin_scan(void)
{
  demo_scan_best_power_mw = -1;
  demo_scan_best_code = DEMO_CODE_INITIAL;
  demo_step_index = 0U;
  demo_low_voltage_count = 0U;
  if (!demo_set_code(DEMO_CODE_MIN))
  {
    demo_fault("MCP_SET_SCAN");
    return;
  }
  demo_state = DEMO_SCAN;
  demo_panel(true);
  demo_log("#SCAN_START");
}

void MPPT_Demo_Init(uint8_t ina219_ready)
{
  demo_panel(false);
  demo_last_tick = HAL_GetTick();
  demo_last_attempt = demo_last_tick - DEMO_RETRY_MS;
  demo_state = DEMO_WAIT;
  demo_log_dropped = 0U;
  demo_log("#SOLARBANK_REV_A_MPPT_DEMO_V1");
  demo_log("#CAUTION,MCP4018_controls_TP4056_charge_current_not_converter_duty_cycle");
  demo_log("time_ms,phase,run,step_pos,code,ohm_nom,panel_mv,current_centi_ma,power_mw,delta_mw,next_code,direction,battery_mv,lost_rows");

  if (!ina219_ready)
  {
    demo_fault("INA219_NOT_READY");
    return;
  }
  uint16_t config, calibration;
  if (!demo_read_ina(INA219_REG_CONFIG, &config) ||
      !demo_read_ina(INA219_REG_CALIBRATION, &calibration))
  {
    demo_fault("INA219_READ_CONFIG");
    return;
  }
  if (calibration != 16384U)
  {
    demo_fault("INA219_CALIBRATION");
    return;
  }
  /* A 12V nominal PV panel can have Voc above 16V. Use the 32V bus range;
   * the INA219 input MUST still be kept within its hardware voltage rating. */
  if (!demo_write_ina(INA219_REG_CONFIG,
                      (uint16_t)(config | INA219_CONFIG_BVOLTAGERANGE_32V)))
  {
    demo_fault("INA219_SET_32V");
    return;
  }
  if (!demo_set_code(DEMO_CODE_INITIAL))
  {
    demo_fault("MCP_INIT_OR_READBACK");
    return;
  }
  demo_log("#READY,waiting_for_panel_and_battery");
}

void MPPT_Demo_Task(void)
{
  uint32_t now = HAL_GetTick();
  if (demo_state == DEMO_FAULT) return;

  if (demo_state == DEMO_DONE)
  {
    /* Button PA8 restarts the test after it finishes; no automatic charging. */
    extern volatile uint8_t user_button_pressed;
    if (user_button_pressed)
    {
      user_button_pressed = 0U;
      MPPT_Demo_Init(1U);
    }
    return;
  }

  if ((uint32_t)(now - demo_last_tick) < DEMO_SAMPLE_INTERVAL_MS) return;
  demo_last_tick = now;

#if DEMO_RESPECT_USB_DETECT
  if (HAL_GPIO_ReadPin(USB_input_GPIO_Port, USB_input_Pin) == GPIO_PIN_RESET)
  {
    demo_fault("USB_DETECTED_STOP");
    return;
  }
#endif

  uint16_t battery_mv = 0U, panel_mv = 0U;
  int32_t current_centi_ma = 0L, power_mw = 0L;
  if (!demo_measure_battery(&battery_mv))
  {
    demo_fault("ADC_BATTERY");
    return;
  }
  if (battery_mv < DEMO_BATTERY_MIN_MV || battery_mv > DEMO_BATTERY_MAX_MV)
  {
    demo_fault("BATTERY_OUTSIDE_DEMO_RANGE");
    return;
  }
  if (!demo_measure_panel(&panel_mv, &current_centi_ma, &power_mw))
  {
    demo_fault("INA219_MEASUREMENT");
    return;
  }
  if (panel_mv > DEMO_PANEL_MAX_MV)
  {
    demo_fault("PANEL_VOLTAGE_LIMIT");
    return;
  }

  if (demo_state == DEMO_WAIT)
  {
    demo_csv("WAIT", demo_code, 0, 0, panel_mv,
             current_centi_ma, power_mw, battery_mv);
    if ((uint32_t)(now - demo_last_attempt) >= DEMO_RETRY_MS &&
        panel_mv >= DEMO_PANEL_START_MV)
    {
      demo_last_attempt = now;
      demo_begin_scan();
    }
    return;
  }

  if (panel_mv < DEMO_PANEL_MIN_MV)
  {
    demo_low_voltage_count++;
    if (demo_low_voltage_count >= 2U)
    {
      demo_panel(false);
      demo_state = DEMO_WAIT;
      demo_last_attempt = now;
      demo_log("#RETRY,PV_VOLTAGE_TOO_LOW");
      return;
    }
  }
  else
  {
    demo_low_voltage_count = 0U;
  }

  if (current_centi_ma < 0L)
  {
    demo_fault("INA219_NEGATIVE_CURRENT_CHECK_POLARITY");
    return;
  }

  if (demo_state == DEMO_SCAN)
  {
    if (power_mw > demo_scan_best_power_mw)
    {
      demo_scan_best_power_mw = power_mw;
      demo_scan_best_code = demo_code;
    }
    uint8_t next_code = (uint8_t)(demo_code + DEMO_SCAN_STEP);
    if (next_code > DEMO_CODE_MAX || next_code < demo_code)
    {
      next_code = DEMO_CODE_MAX;
    }
    demo_csv("SCAN", next_code, 1, 0, panel_mv,
             current_centi_ma, power_mw, battery_mv);
    if (demo_code == DEMO_CODE_MAX)
    {
      char line[96];
      (void)snprintf(line, sizeof(line), "#SCAN_BEST,code=%u,power_mw=%ld",
                     (unsigned)demo_scan_best_code,
                     (long)demo_scan_best_power_mw);
      demo_log(line);
      demo_begin_run();
    }
    else if (!demo_set_code(next_code))
    {
      demo_fault("MCP_SCAN_STEP");
    }
    return;
  }

  if (demo_state == DEMO_RUN)
  {
    int32_t delta_mw = 0;
    if (demo_previous_valid)
    {
      delta_mw = power_mw - demo_previous_power_mw;
      if (delta_mw < -DEMO_POWER_DEADBAND_MW)
      {
        demo_direction = (int8_t)-demo_direction;
      }
    }
    int16_t next_code = (int16_t)demo_code +
                        (int16_t)demo_direction * (int16_t)demo_steps[demo_step_index];
    if (next_code < DEMO_CODE_MIN || next_code > DEMO_CODE_MAX)
    {
      demo_direction = (int8_t)-demo_direction;
      next_code = (int16_t)demo_code +
                  (int16_t)demo_direction * (int16_t)demo_steps[demo_step_index];
    }
    if (next_code < DEMO_CODE_MIN) next_code = DEMO_CODE_MIN;
    if (next_code > DEMO_CODE_MAX) next_code = DEMO_CODE_MAX;

    demo_csv("RUN", (uint8_t)next_code, demo_direction, delta_mw,
             panel_mv, current_centi_ma, power_mw, battery_mv);
    demo_previous_power_mw = power_mw;
    demo_previous_valid = true;
    demo_sample_count++;

    if (demo_sample_count >= DEMO_RUN_SAMPLES)
    {
      demo_log("#RUN_END");
      demo_step_index++;
      if (demo_step_index >= (sizeof(demo_steps) / sizeof(demo_steps[0])))
      {
        demo_panel(false);
        demo_state = DEMO_DONE;
        demo_log("#DONE,panel_disconnected_press_button_PA8_to_restart");
      }
      else
      {
        demo_begin_run();
      }
    }
    else if (!demo_set_code((uint8_t)next_code))
    {
      demo_fault("MCP_RUN_STEP");
    }
  }
}
