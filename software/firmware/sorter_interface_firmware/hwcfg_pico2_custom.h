// Custom hwcfg voor Pico 2 met losse TMC2209-drivers (geen basically PCB,
// zelf bedraad, alles op 1 perfboard). Elke waarde hieronder komt 1-op-1
// uit de daadwerkelijke, geverifieerde bedrading.
//
// Pinout:
//   C1_DIR=2   C1_STEP=3    (adres 0, uart0)
//   C2_DIR=4   C2_STEP=5    (adres 1, uart0)
//   C3_DIR=6   C3_STEP=7    (adres 2, uart0)
//   CAR_DIR=8  CAR_STEP=9   (adres 3, uart0)
//   CHUTE_DIR=10 CHUTE_STEP=11 (geen UART, plain STEP/DIR-driver)
//   TMC_UART_TX=12 TMC_UART_RX=13 (enige UART-bus, 1 bordje)
//   HALL_PIN (carousel/chamber positie) = 18
//   CHUTE_LIMIT_PIN = 19
//   CAROUSEL_HOME_EXTRA_PIN = 21 (los aangesloten, om aan de frontend's
//     vaste "input channel 2"-eis te voldoen)
//   LED_PIN = 5

const char *const HW_ID = "pico2_custom";
const uint8_t STEPPER_COUNT = 5;

// Volgorde: c1, c2, c3, carousel, chute
const uint8_t STEPPER_STEP_PINS[] = {3, 5, 7, 9, 11};
const uint8_t STEPPER_DIR_PINS[] = {2, 4, 6, 8, 10};

#ifdef FIRMWARE_ROLE_DISTRIBUTION
const char *const STEPPER_NAMES[] = {
    "c_channel_1_rotor", // ch0 — STEP=GP3,  DIR=GP2  — uart0 addr0
    "c_channel_2_rotor", // ch1 — STEP=GP5,  DIR=GP4  — uart0 addr1
    "c_channel_3_rotor", // ch2 — STEP=GP7,  DIR=GP6  — uart0 addr2
    "carousel",          // ch3 — STEP=GP9,  DIR=GP8  — uart0 addr3
    "chute_stepper",     // ch4 — STEP=GP11, DIR=GP10 — geen UART (plain STEP/DIR-driver)
};
#else
const char *const STEPPER_NAMES[] = {
    "first_c_channel_rotor", "second_c_channel_rotor", "third_c_channel_rotor", "carousel", "chute_stepper",
};
#endif

// EEN UART-bus — alle 4 TMC2209's (c1/c2/c3/carousel) samen op bus 0.
// De chute heeft geen UART nodig (directe STEP/DIR-driver), maar elk
// kanaal in het systeem verwacht toch een bus/adres-toewijzing — geef
// de chute daarom gewoon adres 4 op dezelfde bus; er wordt nooit echt
// UART-verkeer naar dat adres gestuurd, dus dit is onschadelijk.
#define TMC_UART_BUS_COUNT 1
uart_inst_t *const TMC_UART_BUSES[] = {uart0};
const int TMC_UART_BUS_TX_PINS[] = {12};
const int TMC_UART_BUS_RX_PINS[] = {13};
const int TMC_UART_BAUDRATE = 400000;

const uint8_t TMC_UART_BUS_INDEX[] = {0, 0, 0, 0, 0};
const uint8_t TMC_UART_ADDRESSES[] = {0, 1, 2, 3, 4};

const int STEPPER_nEN_PINS[] = {0, 0, 0, 0, 0};       // EN-pin permanent naar GND bedraad, geen los GPIO nodig
const int STEPPER_DIAG_PINS[] = {-1, -1, -1, -1, -1}; // StallGuard DIAG niet bedraad — optioneel

// Digital inputs: Hall-sensor (carousel/chamber), chute limit switch,
// en een 3e, los aangesloten sensor puur om aan de frontend's vaste
// "carousel home input channel 2"-eis te voldoen.
const uint8_t DIGITAL_INPUT_COUNT = 3;
const int digital_input_pins[] = {18, 19, 21};

// Digital outputs: WS2812 LED-ring
const uint8_t DIGITAL_OUTPUT_COUNT = 1;
const int digital_output_pins[] = {5};
const int FAN0_OUTPUT_CHANNEL = -1;
// LED_OUTPUT_COUNT = simpele PWM-gedimde indicator-LEDs (basically's eigen
// boards hebben die); onze WS2812-ring is GEEN PWM-output maar een
// adresseerbare strip met een eigen bit-protocol — die twee zijn niet
// hetzelfde. Op 0 zetten voorkomt dat de firmware digital_output_pins[0]
// verkeerd als een simpele PWM-LED probeert aan te sturen.
const uint8_t LED_OUTPUT_COUNT = 0;

// I2C voor een eventuele toekomstige PCA9685-servo — nog niet fysiek
// aangesloten. GP6/GP7 zijn vrij (botsen met niets uit de lijst hierboven).
i2c_inst_t *const I2C_PORT = i2c1;
const int I2C_SDA_PIN = 0;
const int I2C_SCL_PIN = 1;
const uint8_t SERVO_I2C_ADDRESS = 0x40;
