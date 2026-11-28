"""Wi-Fi TEST kaynağı — TUFAN-monitor'e seri port yerine Wi-Fi logger'ından veri.

Zincir:
    ESP32 ──Wi-Fi/MQTT──> HiveMQ ──> logger.py (TUFAN-UKS-TELEMETRY/pc/wifi-telemetri)
                                        │  logs/wifi_*.csv (kalıcı kayıt)
                                        └─ GET /api/lines?since=N
    BU MODÜL ──> TEL satırlarını UKS'in yaptığı dönüşümle "CSV," satırına çevirir
             └─> serial_worker (seri portla AYNI kayıt/GUI yolu)

Kullanım:  python monitor.py --port WIFI                      (http://127.0.0.1:8080)
           python monitor.py --port WIFI:http://192.168.1.20:8080

Neden dönüşüm burada: Monitor, UKS'in seri porttan bastığı 7 alanlı
"CSV,ts,spd_x10,tempH,packV,soc,seq" satırını bekler. Seri yolda bu satırı UKS
(STM32) üretir: telemetry.c::Decode_Line 19 alanlı TEL'i aralık kontrolüyle
çözer, main.c TEL_VALID olan her pakette CSV basar. Wi-Fi yolunda UKS kartı
yok; `tel_to_uks_csv` AYNI kuralları uygular (aynı aralıklar, aynı alan
seçimi). Kural değişirse iki yer birlikte güncellenmelidir.

Kayıt ayrımı: bu kaynakla yazılan dosyalar `_WIFI` ekini taşır
(telem_..._WIFI.csv) ve gerçek jüri kaydıyla (LoRa→UKS→seri) KARIŞMAZ —
SIMULATE modundaki `_SIM` ile aynı desen. Bu yol jüri kaydının yerini TUTMAZ.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

import serial

WIFI_PORT_PREFIX = "WIFI"
DEFAULT_LOGGER_URL = "http://127.0.0.1:8080"

# UKS telemetry.c::Decode_Line Parse_Int/Parse_U32 sınırları (TEL v2, 19 alan).
TEL_PROTOCOL_VERSION = 2
TEL_RPM_MAX = 20000
_UINT32_MAX = 0xFFFFFFFF
_TEL_RANGES = (
    # (alan indeksi, min, max)  — f[0] "TEL" etiketi ayrıca kontrol edilir
    (1, 0, 255),                 # ver
    (2, 0, _UINT32_MAX),         # seq
    (3, 0, 65535),               # rpm
    (4, -32768, 32767),          # "torque" (motor voltajı deciV)
    (5, 0, 255),                 # motorErr
    (6, 0, 1),                   # motorValid
    (7, 0, 1),                   # motorTimeout
    (8, 0, 65535),               # cellVMax (deci-mV)
    (9, 0, 65535),               # cellVMin
    (10, -128, 127),             # tempH
    (11, -128, 127),             # tempL
    (12, 1, 4),                  # sysState
    (13, 0, 65535),              # packV (deciV)
    (14, -2147483647, 2147483647),  # current (centi-A)
    (15, 0, 10000),              # soc (yüzde x100)
    (16, 0, 1),                  # bmsValid
    (17, 0, _UINT32_MAX),        # ts_ms
    (18, 0, 3000),               # spd_x10
)


def is_wifi_port(port) -> bool:
    return isinstance(port, str) and (
        port.upper() == WIFI_PORT_PREFIX or port.upper().startswith(WIFI_PORT_PREFIX + ":")
    )


def logger_url_from_port(port: str) -> str:
    """'WIFI' -> varsayılan adres; 'WIFI:http://h:p' -> 'http://h:p'."""
    rest = port[len(WIFI_PORT_PREFIX):].lstrip(":").strip()
    if not rest:
        return DEFAULT_LOGGER_URL
    if "://" not in rest:
        rest = "http://" + rest
    return rest.rstrip("/")


def tel_to_uks_csv(line: str) -> str | None:
    """19 alanlı TEL v2 satırını UKS'in seri porta bastığı CSV satırına
    çevirir (CRLF'siz). UKS'in reddedeceği satır için None döner."""
    f = line.strip().split(",")
    if len(f) != 19 or f[0] != "TEL":
        return None
    try:
        v = [0] + [int(x) for x in f[1:]]
    except ValueError:
        return None
    for idx, lo, hi in _TEL_RANGES:
        if not (lo <= v[idx] <= hi):
            return None
    if v[1] != TEL_PROTOCOL_VERSION or v[3] > TEL_RPM_MAX:
        return None
    # main.c: printf("CSV,%lu,%u,%d,%u,%u,%lu", ts, spd_x10, tempH, packV, soc, seq)
    return f"CSV,{v[17]},{v[18]},{v[10]},{v[13]},{v[15]},{v[2]}"


class WifiLoggerSource:
    """serial.Serial yerine geçen, readline() arayüzlü Wi-Fi logger istemcisi.

    - Açılışta logger'a ulaşılamazsa serial.SerialException fırlatır →
      serial_worker "port bulunamadı" yoluna girip periyodik yeniden dener.
    - Okuma sırasında bağlantı koparsa OSError fırlatır → serial_worker
      "port koptu" yoluna girip yeniden bağlanır (aynı dosyada devam).
    - Yeni satır yoksa `poll_sec` bekleyip b"" döner (seri timeout gibi).
    - `link_timeout_sec` boyunca yeni satır gelmezse bir kez "LINK,DOWN",
      satırlar geri gelince "LINK,UP" üretir (UKS'in seri porttaki
      davranışının karşılığı; GUI bağlantı göstergesi bunu kullanır).
    - Logger yeniden başlarsa (run_id değişir) baştan (since=0) okunur;
      tekrar eden satırlar serial_worker'ın (seq, zaman_ms) dedup'ıyla elenir.
    """

    def __init__(self, base_url: str, poll_sec: float = 0.5, timeout: float = 3.0,
                 batch: int = 500, start_from_now: bool = False,
                 link_timeout_sec: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.poll_sec = poll_sec
        self.timeout = timeout
        self.batch = batch
        self._pending: list[bytes] = []
        self._last_no = 0
        self._run_id = None
        self.link_timeout_sec = link_timeout_sec
        self._last_rx = time.monotonic()
        self._link_down = False
        self.converted = 0
        self.rejected = 0
        try:
            status = self._get_json("/api/status")
        except OSError as exc:
            raise serial.SerialException(f"Wi-Fi logger'a ulaşılamıyor ({self.base_url}): {exc}")
        self._run_id = status.get("run_id")
        if start_from_now:
            self._last_no = int(status.get("last_no", 0))

    def _get_json(self, path: str) -> dict:
        with urllib.request.urlopen(self.base_url + path, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _fetch(self) -> None:
        q = urllib.parse.urlencode({"since": self._last_no, "limit": self.batch})
        try:
            j = self._get_json("/api/lines?" + q)
        except (OSError, ValueError) as exc:  # URLError, timeout, bozuk JSON
            raise OSError(f"Wi-Fi logger baglantisi koptu: {exc}") from exc
        if self._run_id is not None and j.get("run_id") != self._run_id:
            self._run_id = j.get("run_id")
            self._last_no = 0  # logger yeniden başladı: yeni oturumu baştan oku
            return
        self._run_id = j.get("run_id")
        rows = j.get("lines", [])
        now = time.monotonic()
        if rows:
            self._last_rx = now
            if self._link_down:
                self._link_down = False
                self._pending.append(b"LINK,UP\r\n")
        elif not self._link_down and now - self._last_rx >= self.link_timeout_sec:
            # UKS'in LINK,DOWN davranışının karşılığı: veri kesildi.
            self._link_down = True
            self._pending.append(b"LINK,DOWN\r\n")
        for row in rows:
            self._last_no = max(self._last_no, int(row["no"]))
            csv = tel_to_uks_csv(row.get("line", ""))
            if csv is None:
                self.rejected += 1
                continue
            self.converted += 1
            self._pending.append((csv + "\r\n").encode("utf-8"))

    def readline(self) -> bytes:
        if not self._pending:
            self._fetch()
            if not self._pending:
                time.sleep(self.poll_sec)
                return b""
        return self._pending.pop(0)

    def close(self) -> None:
        self._pending.clear()
