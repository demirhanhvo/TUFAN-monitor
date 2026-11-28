"""Wi-Fi TEST kaynağı (wifi_source.py) testleri.

- tel_to_uks_csv: UKS Decode_Line + main.c CSV dönüşümünün birebir karşılığı
- --port WIFI ayrıştırma ve _WIFI dosya eki (jüri kaydıyla karışmama)
- WifiLoggerSource: sahte logger HTTP API'sine karşı okuma, logger yeniden
  başlaması, LINK,DOWN/UP, ulaşılamama
- uçtan uca: serial_worker + WifiLoggerSource -> telem_..._WIFI.csv
"""

import http.server
import json
import queue
import socketserver
import threading
import time

import pytest
import serial

import config
import monitor_core
import wifi_source
from csv_logger import HEADER


def tel(seq, ts=None, spd=452, temp_h=31, pack=795, soc=8950, **over):
    ts = seq * 200 if ts is None else ts
    f = ["TEL", 2, seq, 428, 790, 0, 1, 0, 33150, 33030, temp_h, 28, 1, pack, -1650, soc, 1, ts, spd]
    for k, v in over.items():
        f[int(k[1:])] = v
    return ",".join(str(x) for x in f)


# --- tel_to_uks_csv ---------------------------------------------------------
def test_tel_to_uks_csv_field_mapping():
    # UKS main.c: CSV,ts_ms,spd_x10,tempH,packV,soc,seq
    assert wifi_source.tel_to_uks_csv(tel(7, ts=1400)) == "CSV,1400,452,31,795,8950,7"
    assert wifi_source.tel_to_uks_csv(tel(7) + "\r\n") is not None


@pytest.mark.parametrize("line", [
    "",
    "CSV,1,2,3,4,5,6",
    tel(1)[:-4],                      # eksik alan
    tel(1) + ",1",                    # fazla alan
    tel(1).replace("TEL", "TEX", 1),  # etiket
    tel(1, f1=3),                     # protokol sürümü
    tel(1, f3=20001),                 # TEL_RPM_MAX
    tel(1, f12=0),                    # sysState 1..4
    tel(1, f12=5),
    tel(1, f15=10001),                # soc
    tel(1, f18=3001),                 # spd_x10
    tel(1, f10=128),                  # tempH int8
    tel(1, f6=2),                     # bayrak 0/1
    tel(1, f13="7x5"),                # sayı değil
])
def test_tel_to_uks_csv_rejects_what_uks_rejects(line):
    assert wifi_source.tel_to_uks_csv(line) is None


def test_converted_line_passes_monitor_parser():
    from csv_logger import parse_csv_line
    p = parse_csv_line(wifi_source.tel_to_uks_csv(tel(3, ts=600)))
    assert p == {"timestamp_ms": 600, "speed_kmh_x10": 452, "temp_c": 31,
                 "pack_voltage_deciv": 795, "soc_hundredths": 8950, "seq": 3}


# --- port ayrıştırma / dosya eki --------------------------------------------
def test_wifi_port_parsing():
    assert wifi_source.is_wifi_port("WIFI") and wifi_source.is_wifi_port("wifi:http://x:1")
    assert not wifi_source.is_wifi_port("COM5") and not wifi_source.is_wifi_port("SIMULATE")
    assert not wifi_source.is_wifi_port(None)
    assert wifi_source.logger_url_from_port("WIFI") == "http://127.0.0.1:8080"
    assert wifi_source.logger_url_from_port("WIFI:192.168.1.5:8080") == "http://192.168.1.5:8080"
    assert wifi_source.logger_url_from_port("WIFI:http://h:9/") == "http://h:9"


def test_wifi_suffix_and_previous_session_separation(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SERIAL_PORT", "WIFI")
    assert monitor_core._simulate_suffix() == "_WIFI"
    real = tmp_path / "telem_20260101_000000.csv"
    wifi = tmp_path / "telem_20260101_000001_WIFI.csv"
    sim = tmp_path / "telem_20260101_000002_SIM.csv"
    for p in (real, wifi, sim):
        p.write_text(HEADER + "\n")
    assert monitor_core.find_previous_session_file(str(tmp_path), suffix="") == str(real)
    assert monitor_core.find_previous_session_file(str(tmp_path), suffix="_WIFI") == str(wifi)
    assert monitor_core.find_previous_session_file(str(tmp_path), suffix="_SIM") == str(sim)


# --- sahte logger ------------------------------------------------------------
class FakeLogger:
    def __init__(self):
        self.run_id = "run-a"
        self.rows = []  # (no, line)
        self.fail = False
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if outer.fail:
                    self.send_response(500); self.end_headers(); return
                if self.path.startswith("/api/status"):
                    body = {"run_id": outer.run_id, "last_no": len(outer.rows)}
                else:
                    since = int(self.path.split("since=")[1].split("&")[0])
                    body = {"run_id": outer.run_id,
                            "lines": [{"no": n, "pc_ms": 0, "line": l}
                                      for n, l in outer.rows if n > since]}
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.httpd = S(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def add(self, *lines):
        for l in lines:
            self.rows.append((len(self.rows) + 1, l))

    def close(self):
        self.httpd.shutdown(); self.httpd.server_close()


@pytest.fixture
def fake_logger():
    f = FakeLogger()
    yield f
    f.close()


def read_all(src, n_calls=5):
    out = []
    for _ in range(n_calls):
        b = src.readline()
        if b:
            out.append(b.decode().strip())
    return out


def test_source_converts_and_skips_rejected(fake_logger):
    fake_logger.add(tel(0), tel(1, f12=9), tel(2))
    src = wifi_source.WifiLoggerSource(fake_logger.url, poll_sec=0.01)
    assert read_all(src) == ["CSV,0,452,31,795,8950,0", "CSV,400,452,31,795,8950,2"]
    assert src.converted == 2 and src.rejected == 1
    fake_logger.add(tel(3))
    assert read_all(src) == ["CSV,600,452,31,795,8950,3"]  # yalnız yeni satır


def test_source_rereads_after_logger_restart(fake_logger):
    fake_logger.add(tel(0))
    src = wifi_source.WifiLoggerSource(fake_logger.url, poll_sec=0.01)
    assert read_all(src) == ["CSV,0,452,31,795,8950,0"]
    fake_logger.run_id, fake_logger.rows = "run-b", []
    fake_logger.add(tel(50))
    assert read_all(src) == ["CSV,10000,452,31,795,8950,50"]


def test_source_link_down_then_up(fake_logger):
    src = wifi_source.WifiLoggerSource(fake_logger.url, poll_sec=0.01, link_timeout_sec=0.05)
    time.sleep(0.08)
    assert "LINK,DOWN" in read_all(src, 3)
    assert "LINK,DOWN" not in read_all(src, 3)  # bir kez
    fake_logger.add(tel(0))
    assert read_all(src, 3) == ["LINK,UP", "CSV,0,452,31,795,8950,0"]


def test_source_unreachable_at_open_raises_serial_exception():
    with pytest.raises(serial.SerialException):
        wifi_source.WifiLoggerSource("http://127.0.0.1:9", timeout=0.5)


def test_source_drop_during_read_raises_oserror(fake_logger):
    src = wifi_source.WifiLoggerSource(fake_logger.url, poll_sec=0.01)
    fake_logger.fail = True
    with pytest.raises(OSError):
        src.readline()


# --- uçtan uca: serial_worker ------------------------------------------------
def test_worker_records_wifi_data_into_wifi_suffixed_file(tmp_path, monkeypatch, fake_logger):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "SERIAL_PORT", "WIFI:" + fake_logger.url)
    fake_logger.add(tel(0, ts=1000), tel(1, ts=1200), tel(1, ts=1200))  # son satır tekrar

    q, stop = queue.Queue(), threading.Event()
    w = threading.Thread(target=monitor_core.serial_worker, args=(q, stop),
                         kwargs={"reconnect_interval": 0.05}, daemon=True)
    w.start()
    seen, deadline = [], time.monotonic() + 5
    while len([m for m in seen if m["type"] == "csv"]) < 2 and time.monotonic() < deadline:
        try:
            seen.append(q.get(timeout=0.2))
        except queue.Empty:
            pass
    time.sleep(0.3)
    stop.set(); w.join(timeout=3)
    assert not w.is_alive()

    files = list((tmp_path / "logs").glob("telem_*.csv"))
    assert len(files) == 1 and files[0].name.endswith("_WIFI.csv")
    rows = files[0].read_text(encoding="utf-8").splitlines()
    assert rows[0] == HEADER and len(rows) == 3  # başlık + 2 satır (tekrar elendi)
    assert rows[1].startswith("1000;45.2;31;79.5;")
    events = list((tmp_path / "logs").glob("events_*_WIFI.log"))
    assert events and "Wi-Fi TEST kaynagi" in events[0].read_text(encoding="utf-8")
