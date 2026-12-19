// FEMRO ESP32 Bot (Arduino IDE)
// Libraries needed (install via Sketch -> Include Library -> Manage Libraries):
//   1. PubSubClient (by Nick O'Leary)
//   2. ArduinoJson (by Benoit Blanchon, v7+)

#include <ArduinoJson.h>
#include <Preferences.h>
#include <PubSubClient.h>
#include <WiFi.h>

// ====== 1. EDIT THESE SETTINGS BEFORE UPLOADING ======
const char *WIFI_SSID = "ACT-ai_102833818318";
const char *WIFI_PASSWORD = "65689087";
const char *MQTT_BROKER = "192.168.0.5"; // Your PC's IPv4 from `ipconfig`
const int MQTT_PORT = 1883;

const int BOT_ID = 3; // Unique ID (don't clash with sim_bot IDs)
const int START_X = 0;
const int START_Y = 1;
const float START_BATTERY = 100.0;
const int START_HEADING = 0; // 0:+X, 1:+Y, 2:-X, 3:-Y

// L298N Motor Driver Pins (DOIT ESP32 DEVKIT V1)
const int motor1En = 25;   // D25 -> ENA
const int motor2En = 26;   // D26 -> ENB
const int motor1Pin1 = 18; // D18 -> IN1
const int motor1Pin2 = 19; // D19 -> IN2
const int motor2Pin1 = 21; // D21 -> IN3
const int motor2Pin2 = 22; // D22 -> IN4

// Tune these timings for your motors & grid square size (milliseconds)
const unsigned long STEP_FORWARD_MS = 800;   // time to drive 1 grid cell
const unsigned long TURN_90_MS = 450;        // time to turn 90 degrees
const unsigned long STATION_PAUSE_MS = 1000; // pause at pickup / dropoff
// =====================================================

const float W1 = 1.0;
const float W2 = 5.0;
const float LOW_BATTERY = 10.0;
const unsigned long PEER_TIMEOUT_MS = 3000;
const int CHARGER_X = 0;
const int CHARGER_Y = 0;
const float DRAIN_PER_STEP = 1.0;

struct BotState {
  int x;
  int y;
  float battery;
  String state; // "idle", "busy", "charging"
};

struct PeerInfo {
  bool valid;
  int id;
  int x;
  int y;
  float battery;
  String state;
  unsigned long lastSeenMs;
};

struct JobTask {
  bool active;
  long jobId;
  int px, py;
  int dx, dy;
  bool toPickup; // true = going to pickup, false = going to dropoff
};

const int MAX_PEERS = 10;
PeerInfo peers[MAX_PEERS];

BotState me = {START_X, START_Y, START_BATTERY, "idle"};
JobTask task = {false, 0, 0, 0, 0, 0, true};
long lastJobId = 0;
unsigned long lastTickMs = 0;
int heading = START_HEADING; // 0:+X, 1:+Y, 2:-X, 3:-Y
bool manualActive = false;
unsigned long manualStopAtMs = 0;
const unsigned long MANUAL_PULSE_MS = 600;
int motorSpeed = 255; // PWM 0-255 on ENA/ENB

unsigned long stepForwardMs = STEP_FORWARD_MS;
unsigned long turn90Ms = TURN_90_MS;
unsigned long pickupWaitMs = STATION_PAUSE_MS;
unsigned long dropoffWaitMs = STATION_PAUSE_MS;
Preferences prefs;
bool calibActive = false;
unsigned long calibStartMs = 0;

WiFiClient espClient;
PubSubClient mqtt(espClient);

int manhattan(int ax, int ay, int bx, int by) {
  return abs(ax - bx) + abs(ay - by);
}

float calcScore(float batt, int x, int y, int px, int py) {
  return batt * W1 - manhattan(x, y, px, py) * W2;
}

void updatePeer(int id, int x, int y, float batt, const char *state) {
  int freeIdx = -1;
  for (int i = 0; i < MAX_PEERS; i++) {
    if (peers[i].valid && peers[i].id == id) {
      peers[i].x = x;
      peers[i].y = y;
      peers[i].battery = batt;
      peers[i].state = state;
      peers[i].lastSeenMs = millis();
      return;
    }
    if (!peers[i].valid && freeIdx == -1) {
      freeIdx = i;
    }
  }
  if (freeIdx != -1) {
    peers[freeIdx] = {true, id, x, y, batt, String(state), millis()};
  }
}

void publishStatus() {
  JsonDocument doc;
  doc["bot_id"] = BOT_ID;
  doc["x"] = me.x;
  doc["y"] = me.y;
  doc["battery"] = round(me.battery * 10.0) / 10.0;
  doc["state"] = me.state;
  doc["step_ms"] = stepForwardMs;
  doc["turn_ms"] = turn90Ms;
  doc["pickup_ms"] = pickupWaitMs;
  doc["drop_ms"] = dropoffWaitMs;

  char buf[256];
  serializeJson(doc, buf);
  String topic = "warehouse/bot_status/" + String(BOT_ID);
  mqtt.publish(topic.c_str(), buf);
}

void publishClaim(long jobId) {
  JsonDocument doc;
  doc["job_id"] = jobId;
  doc["bot_id"] = BOT_ID;

  char buf[96];
  serializeJson(doc, buf);
  mqtt.publish("warehouse/job_claim", buf);
}

void publishDeliveryDone(long jobId) {
  JsonDocument doc;
  doc["job_id"] = jobId;
  doc["bot_id"] = BOT_ID;

  char buf[96];
  serializeJson(doc, buf);
  mqtt.publish("warehouse/delivery_done", buf);
}

void publishLowBatteryAlert() {
  JsonDocument doc;
  doc["bot_id"] = BOT_ID;
  doc["alert"] = "low_battery";
  doc["battery"] = me.battery;

  char buf[128];
  serializeJson(doc, buf);
  String topic = "warehouse/bot_alert/" + String(BOT_ID);
  mqtt.publish(topic.c_str(), buf);
}

void handleJob(JsonDocument &doc) {
  long jid = doc["job_id"] | 0L;
  if (jid <= lastJobId)
    return;
  lastJobId = jid;

  if (me.state != "idle" || me.battery <= LOW_BATTERY)
    return;

  int px = doc["px"] | 0;
  int py = doc["py"] | 0;
  int dx = doc["dx"] | 0;
  int dy = doc["dy"] | 0;

  float myScore = calcScore(me.battery, me.x, me.y, px, py);
  unsigned long now = millis();

  for (int i = 0; i < MAX_PEERS; i++) {
    if (!peers[i].valid)
      continue;
    if (now - peers[i].lastSeenMs > PEER_TIMEOUT_MS)
      continue;
    if (peers[i].state != "idle" || peers[i].battery <= LOW_BATTERY)
      continue;

    float s = calcScore(peers[i].battery, peers[i].x, peers[i].y, px, py);
    if (s > myScore || (s == myScore && peers[i].id < BOT_ID)) {
      Serial.printf("[bot %d] job %ld: bot %d scores higher, not bidding\n",
                    BOT_ID, jid, peers[i].id);
      return;
    }
  }

  publishClaim(jid);
  me.state = "busy";
  task = {true, jid, px, py, dx, dy, true};
  Serial.printf("[bot %d] WON job %ld (score %.1f)\n", BOT_ID, jid, myScore);
}

void onMqttMessage(char *topic, byte *payload, unsigned int length) {
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, payload, length);
  if (err)
    return;

  String t(topic);
  if (t == "warehouse/jobs") {
    handleJob(doc);
  } else if (t.startsWith("warehouse/bot_status/")) {
    int bid = doc["bot_id"] | -1;
    if (bid != -1 && bid != BOT_ID) {
      updatePeer(bid, doc["x"] | 0, doc["y"] | 0, doc["battery"] | 0.0f,
                 doc["state"] | "idle");
    }
  } else if (t == "warehouse/job_claim") {
    int bid = doc["bot_id"] | -1;
    long jid = doc["job_id"] | 0L;
    if (bid != BOT_ID && jid > lastJobId) {
      lastJobId = jid;
    }
  } else if (t == "warehouse/manual") {
    int targetBot = doc["bot_id"] | 0; // 0 = all bots
    if (targetBot != 0 && targetBot != BOT_ID)
      return;
    const char *cmd = doc["cmd"] | "S";
    String cStr(cmd);
    if (!doc["speed"].isNull()) {
      motorSpeed = constrain((int)(doc["speed"] | 255), 0, 255);
      analogWrite(motor1En, motorSpeed);
      analogWrite(motor2En, motorSpeed);
    }
    if (cStr == "SPEED") {
      Serial.printf("[bot %d] manual speed: %d\n", BOT_ID, motorSpeed);
      return;
    }
    unsigned long pulseMs = constrain(
        (unsigned long)(doc["ms"] | (long)MANUAL_PULSE_MS), 50UL, 10000UL);
    if (cStr == "F") {
      moveForward();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "B") {
      moveBackward();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "L") {
      turnLeft();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "R") {
      turnRight();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "FL") {
      forwardLeft();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "FR") {
      forwardRight();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "BL") {
      backwardLeft();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else if (cStr == "BR") {
      backwardRight();
      manualActive = true;
      manualStopAtMs = millis() + pulseMs;
    } else {
      stopMotors();
      manualActive = false;
    }
    Serial.printf("[bot %d] manual cmd: %s (%lu ms)\n", BOT_ID, cmd, pulseMs);
  } else if (t == "warehouse/calibrate") {
    int targetBot = doc["bot_id"] | 0; // 0 = all bots
    if (targetBot != 0 && targetBot != BOT_ID)
      return;
    const char *action = doc["action"] | "";
    String act(action);

    if (act == "start_forward") {
      calibStartMs = millis();
      calibActive = true;
      moveForward();
    } else if (act == "stop_save_step") {
      stopMotors();
      if (calibActive) {
        unsigned long elapsed =
            constrain(millis() - calibStartMs, 100UL, 10000UL);
        stepForwardMs = elapsed;
        prefs.putULong("step_ms", stepForwardMs);
        calibActive = false;
        Serial.printf("[bot %d] learned stepForwardMs = %lu ms\n", BOT_ID,
                      stepForwardMs);
        publishStatus();
      }
    } else if (act == "start_turn") {
      calibStartMs = millis();
      calibActive = true;
      turnRight();
    } else if (act == "stop_save_turn") {
      stopMotors();
      if (calibActive) {
        unsigned long elapsed =
            constrain(millis() - calibStartMs, 100UL, 10000UL);
        turn90Ms = elapsed;
        prefs.putULong("turn_ms", turn90Ms);
        calibActive = false;
        Serial.printf("[bot %d] learned turn90Ms = %lu ms\n", BOT_ID, turn90Ms);
        publishStatus();
      }
    } else if (act == "test_step") {
      moveForward();
      waitAndPumpMqtt(stepForwardMs);
      stopMotors();
    } else if (act == "test_turn") {
      turnRight();
      waitAndPumpMqtt(turn90Ms);
      stopMotors();
    } else if (act == "set") {
      if (!doc["step_ms"].isNull()) {
        stepForwardMs =
            constrain((unsigned long)(doc["step_ms"] | (long)stepForwardMs),
                      100UL, 10000UL);
        prefs.putULong("step_ms", stepForwardMs);
      }
      if (!doc["turn_ms"].isNull()) {
        turn90Ms = constrain((unsigned long)(doc["turn_ms"] | (long)turn90Ms),
                             100UL, 10000UL);
        prefs.putULong("turn_ms", turn90Ms);
      }
      if (!doc["pickup_ms"].isNull()) {
        pickupWaitMs = constrain((unsigned long)(doc["pickup_ms"] | (long)pickupWaitMs),
                                 0UL, 30000UL);
        prefs.putULong("pickup_ms", pickupWaitMs);
      }
      if (!doc["drop_ms"].isNull()) {
        dropoffWaitMs = constrain((unsigned long)(doc["drop_ms"] | (long)dropoffWaitMs),
                                  0UL, 30000UL);
        prefs.putULong("drop_ms", dropoffWaitMs);
      }
      Serial.printf("[bot %d] updated step=%lu, turn=%lu, pickup=%lu, drop=%lu\n",
                    BOT_ID, stepForwardMs, turn90Ms, pickupWaitMs, dropoffWaitMs);
      publishStatus();
    } else if (act == "set_pose") {
      me.x = doc["x"] | START_X;
      me.y = doc["y"] | START_Y;
      heading = doc["heading"] | START_HEADING;
      me.state = "idle";
      task.active = false;
      publishStatus();
    }
  }
}

void moveForward() {
  digitalWrite(motor1Pin1, HIGH);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, HIGH);
  digitalWrite(motor2Pin2, LOW);
}

void moveBackward() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, HIGH);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, HIGH);
}

void turnLeft() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, HIGH);
  digitalWrite(motor2Pin1, HIGH);
  digitalWrite(motor2Pin2, LOW);
}

void turnRight() {
  digitalWrite(motor1Pin1, HIGH);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, HIGH);
}

void stopMotors() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, LOW);
}

// Smooth arc turns (pivot on stopped inner side)
void forwardLeft() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, HIGH);
  digitalWrite(motor2Pin2, LOW);
}

void forwardRight() {
  digitalWrite(motor1Pin1, HIGH);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, LOW);
}

void backwardLeft() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, LOW);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, HIGH);
}

void backwardRight() {
  digitalWrite(motor1Pin1, LOW);
  digitalWrite(motor1Pin2, HIGH);
  digitalWrite(motor2Pin1, LOW);
  digitalWrite(motor2Pin2, LOW);
}

void waitAndPumpMqtt(unsigned long ms) {
  unsigned long start = millis();
  while (millis() - start < ms) {
    mqtt.loop();
    delay(10);
  }
}

void turnTo(int targetDir) {
  int diff = (targetDir - heading + 4) % 4;
  if (diff == 1) {
    turnRight();
    waitAndPumpMqtt(turn90Ms);
  } else if (diff == 2) {
    turnRight();
    waitAndPumpMqtt(turn90Ms * 2);
  } else if (diff == 3) {
    turnLeft();
    waitAndPumpMqtt(turn90Ms);
  }
  stopMotors();
  heading = targetDir;
}

bool stepToward(int tx, int ty) {
  int targetDir = heading;
  if (me.x != tx) {
    targetDir = (tx > me.x) ? 0 : 2; // +X or -X
  } else if (me.y != ty) {
    targetDir = (ty > me.y) ? 1 : 3; // +Y or -Y
  } else {
    return true;
  }

  turnTo(targetDir);
  moveForward();
  waitAndPumpMqtt(stepForwardMs);
  stopMotors();

  if (targetDir == 0)
    me.x += 1;
  else if (targetDir == 1)
    me.y += 1;
  else if (targetDir == 2)
    me.x -= 1;
  else if (targetDir == 3)
    me.y -= 1;

  me.battery = max(0.0f, me.battery - DRAIN_PER_STEP);
  return (me.x == tx && me.y == ty);
}

void tick() {
  if (task.active) {
    int tx = task.toPickup ? task.px : task.dx;
    int ty = task.toPickup ? task.py : task.dy;
    if ((me.x == tx && me.y == ty) || stepToward(tx, ty)) {
      stopMotors();
      if (task.toPickup) {
        Serial.printf("[bot %d] picked up at (%d,%d), waiting %lu ms\n", BOT_ID, tx, ty, pickupWaitMs);
        waitAndPumpMqtt(pickupWaitMs);
        task.toPickup = false;
      } else {
        publishDeliveryDone(task.jobId);
        Serial.printf("[bot %d] DELIVERED job %ld at (%d,%d), waiting %lu ms, battery %.0f%%\n",
                      BOT_ID, task.jobId, tx, ty, dropoffWaitMs, me.battery);
        waitAndPumpMqtt(dropoffWaitMs);
        task.active = false;
        me.state = "idle";
      }
    }
  } else if (me.state == "idle" && me.battery <= LOW_BATTERY) {
    me.state = "charging";
    publishLowBatteryAlert();
    Serial.printf("[bot %d] LOW BATTERY, heading to charger\n", BOT_ID);
  } else if (me.state == "charging") {
    if (me.x != CHARGER_X || me.y != CHARGER_Y) {
      stepToward(CHARGER_X, CHARGER_Y);
    } else {
      me.battery = min(100.0f, me.battery + 10.0f);
      if (me.battery >= 100.0f) {
        me.state = "idle";
        Serial.printf("[bot %d] fully charged, idle\n", BOT_ID);
      }
    }
  }
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED)
    return;
  Serial.printf("Connecting to WiFi %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nWiFi connected, IP: %s\n",
                WiFi.localIP().toString().c_str());
}

void connectMqtt() {
  while (!mqtt.connected()) {
    String clientId = "esp32-bot-" + String(BOT_ID);
    Serial.printf("Connecting to MQTT %s:%d...\n", MQTT_BROKER, MQTT_PORT);
    if (mqtt.connect(clientId.c_str())) {
      Serial.println("MQTT connected!");
      mqtt.subscribe("warehouse/jobs", 1);
      mqtt.subscribe("warehouse/bot_status/+", 0);
      mqtt.subscribe("warehouse/job_claim", 1);
      mqtt.subscribe("warehouse/manual", 1);
      mqtt.subscribe("warehouse/calibrate", 1);
    } else {
      Serial.printf("MQTT failed (rc=%d), retrying in 2s\n", mqtt.state());
      delay(2000);
    }
  }
}

void setup() {
  pinMode(motor1En, OUTPUT);
  pinMode(motor2En, OUTPUT);
  analogWrite(motor1En, motorSpeed);
  analogWrite(motor2En, motorSpeed);

  pinMode(motor1Pin1, OUTPUT);
  pinMode(motor1Pin2, OUTPUT);
  pinMode(motor2Pin1, OUTPUT);
  pinMode(motor2Pin2, OUTPUT);
  stopMotors();

  Serial.begin(115200);
  delay(200);

  prefs.begin("femro", false);
  stepForwardMs = prefs.getULong("step_ms", STEP_FORWARD_MS);
  turn90Ms = prefs.getULong("turn_ms", TURN_90_MS);
  pickupWaitMs = prefs.getULong("pickup_ms", STATION_PAUSE_MS);
  dropoffWaitMs = prefs.getULong("drop_ms", STATION_PAUSE_MS);
  Serial.printf("[bot %d] loaded timings: step=%lu, turn90=%lu, pickup=%lu, drop=%lu\n",
                BOT_ID, stepForwardMs, turn90Ms, pickupWaitMs, dropoffWaitMs);
  connectWiFi();
  mqtt.setServer(MQTT_BROKER, MQTT_PORT);
  mqtt.setCallback(onMqttMessage);
  mqtt.setBufferSize(512);
}

void loop() {
  connectWiFi();
  if (!mqtt.connected()) {
    connectMqtt();
  }
  mqtt.loop();

  unsigned long now = millis();
  if (manualActive && now >= manualStopAtMs) {
    stopMotors();
    manualActive = false;
  }
  if (calibActive && (now - calibStartMs >= 10000UL)) {
    stopMotors();
    calibActive = false;
  }
  if (now - lastTickMs >= 1000) {
    lastTickMs = now;
    tick();
    publishStatus();
  }
}
