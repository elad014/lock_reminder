#include <Arduino.h>
#include <SoftwareSerial.h>

const uint8_t SIM_RX_PIN = 12;
const uint8_t SIM_TX_PIN = 13;
const unsigned long MODEM_BAUD = 9600;
const char APN[] = "internet";

SoftwareSerial sim900(SIM_RX_PIN, SIM_TX_PIN);

void drainModem(void) {
  while (sim900.available()) {
    sim900.read();
  }
}

void readReply(char* reply, size_t replySize, unsigned long timeoutMs) {
  size_t used = 0;
  unsigned long lastByteMs = millis();
  if (replySize > 0) {
    reply[0] = '\0';
  }
  while (millis() - lastByteMs < timeoutMs && used + 1 < replySize) {
    while (sim900.available() && used + 1 < replySize) {
      const char letter = static_cast<char>(sim900.read());
      Serial.write(letter);
      reply[used] = letter;
      used += 1;
      reply[used] = '\0';
      lastByteMs = millis();
    }
  }
}

bool replyHas(const char* reply, const char* token) {
  return token[0] != '\0' && strstr(reply, token) != nullptr;
}

bool sendCommand(const char* command, char* reply, size_t replySize, unsigned long timeoutMs) {
  drainModem();
  Serial.print(">> ");
  Serial.println(command);
  sim900.println(command);
  readReply(reply, replySize, timeoutMs);
  Serial.println();
  return strstr(reply, "OK") != nullptr;
}

bool registered(const char* reply) {
  return replyHas(reply, ",1") || replyHas(reply, ",5");
}

bool readIp(const char* reply, char* ipAddress, size_t ipSize) {
  const char* quote = strchr(reply, '"');
  if (quote == nullptr || ipSize == 0) {
    return false;
  }
  quote += 1;
  const char* end = strchr(quote, '"');
  if (end == nullptr || end == quote) {
    return false;
  }
  size_t length = static_cast<size_t>(end - quote);
  if (length + 1 > ipSize) {
    length = ipSize - 1;
  }
  memcpy(ipAddress, quote, length);
  ipAddress[length] = '\0';
  return strcmp(ipAddress, "0.0.0.0") != 0;
}

bool waitForNetwork(char* reply, size_t replySize) {
  for (int attempt = 1; attempt <= 12; attempt += 1) {
    Serial.print("Network check ");
    Serial.println(attempt);
    sendCommand("AT+CREG?", reply, replySize, 2000);
    if (registered(reply)) {
      return true;
    }
    delay(2000);
  }
  return false;
}

bool openInternet(char* reply, size_t replySize, char* ipAddress, size_t ipSize) {
  sendCommand("AT+CGATT=1", reply, replySize, 8000);
  sendCommand("AT+SAPBR=3,1,\"CONTYPE\",\"GPRS\"", reply, replySize, 2000);
  char apnCommand[48];
  snprintf(apnCommand, sizeof(apnCommand), "AT+SAPBR=3,1,\"APN\",\"%s\"", APN);
  sendCommand(apnCommand, reply, replySize, 2000);
  sendCommand("AT+SAPBR=1,1", reply, replySize, 15000);
  sendCommand("AT+SAPBR=2,1", reply, replySize, 4000);
  return readIp(reply, ipAddress, ipSize);
}

void setup(void) {
  char reply[220];
  char ipAddress[20];
  Serial.begin(115200);
  sim900.begin(MODEM_BAUD);
  delay(2000);

  Serial.println();
  Serial.println("SIM900 internet check");
  Serial.println("GPIO12 listens to SIM900 TX, GPIO13 talks to SIM900 RX");

  if (!sendCommand("AT", reply, sizeof(reply), 1500)) {
    Serial.println("Result: modem is not answering");
    return;
  }
  sendCommand("AT+CPIN?", reply, sizeof(reply), 2000);
  if (!replyHas(reply, "READY")) {
    Serial.println("Result: SIM is not ready");
    return;
  }
  sendCommand("AT+CSQ", reply, sizeof(reply), 2000);
  if (!waitForNetwork(reply, sizeof(reply))) {
    Serial.println("Result: SIM is not registered on the mobile network");
    return;
  }
  if (!openInternet(reply, sizeof(reply), ipAddress, sizeof(ipAddress))) {
    Serial.println("Result: mobile data did not get an internet address");
    return;
  }
  Serial.print("Result: connected, address ");
  Serial.println(ipAddress);
}

void loop(void) {
}
