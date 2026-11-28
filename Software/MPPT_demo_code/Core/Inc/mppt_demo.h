#ifndef MPPT_DEMO_H_
#define MPPT_DEMO_H_

#include <stdint.h>

/* Change to 0 to use the original application loop. */
#define MPPT_DEMO_ENABLED 1

void MPPT_Demo_Init(void);
void MPPT_Demo_Task(void);

#endif
