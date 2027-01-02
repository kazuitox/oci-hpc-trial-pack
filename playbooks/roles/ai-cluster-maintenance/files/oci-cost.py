"""Per-launch, per-session OCI inference estimates from local OTLP usage events."""
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from collections import deque
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import stat
import tempfile
import sys
import time


MODELS = {"grok-4.7", "xai.grok-4.7"}
MAX_RECORDS = 100_000
MAX_BODY = 2 * 1024 * 1024


def request_price(fields, price):
    counts = [fields.get(key) for key in ("input_tokens", "cache_read_tokens", "output_tokens")]
    if (fields.get("model") not in MODELS or
            any(type(count) is not int or count < 0 for count in counts)):
        raise ValueError("Missing or unsupported request usage")
    total_input, cached, output = counts
    if cached > total_input or total_input + output == 0:
        raise ValueError("Inconsistent token usage")
    rate = price["long"] if total_input >= price["long_context_input_tokens"] else price["short"]
    # Responses usage includes cache reads in input and reasoning in output.
    billed = (total_input - cached, cached, output)
    cost = tuple(n * rate[key] / 1_000_000
                 for n, key in zip(billed, ("input", "cached", "output")))
    return billed, cost


def yen(value):
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return "¥0.01未満" if value and not rounded else f"¥{rounded:,.2f}"


class Usage:
    def __init__(self, price):
        self.price = price
        self.sessions = {}
        self.seen = set()
        self.prompt = None
        self.overflow = False
        self.latest = None

    def record(self, fields, timestamp):
        event = fields.get("event.name")
        sid = fields.get("session.id")
        sequence = fields.get("event.sequence")
        if not isinstance(sid, str) or not sid or type(sequence) is not int:
            if event == "grok_code.api_request":
                self.overflow = True
            return
        if event == "grok_code.user_prompt":
            command = fields.get("command_name")
            selected = isinstance(command, str) and command.lstrip("/").split(":")[-1] == "oci-cost"
            key = (timestamp, sequence)
            if self.prompt is None or key > self.prompt[0]:
                self.prompt = (key, sid, selected)
            return
        if event not in ("grok_code.api_request", "grok_code.api_error"):
            return
        key = (sid, sequence)
        if key in self.seen:
            return
        if len(self.seen) >= MAX_RECORDS:
            self.overflow = True
            return
        self.seen.add(key)
        self.latest = sid
        session = self.sessions.setdefault(
            sid, {"cost": [Decimal(0)] * 3, "tokens": [0] * 3, "usage_events": 0, "omitted": 0,
                  "rows": deque(maxlen=20)})
        if event == "grok_code.api_error":
            session["omitted"] += 1
            return
        try:
            billed, cost = request_price(fields, self.price)
        except ValueError:
            session["omitted"] += 1
        else:
            session["usage_events"] += 1
            session["rows"].append([session["usage_events"], *billed, yen(sum(cost))])
            session["tokens"] = [subtotal + added for subtotal, added in zip(session["tokens"], billed)]
            session["cost"] = [subtotal + added for subtotal, added in zip(session["cost"], cost)]

    def report(self):
        # Use the slash invocation's prompt event. Never pick a prior or parallel session's totals.
        if not self.prompt or not self.prompt[2] or abs(time.time_ns() - self.prompt[0][0]) > 120 * 10**9:
            return {"status": "waiting_for_session"}
        return self.summary(self.prompt[1])

    def summary(self, sid):
        session = self.sessions.get(sid)
        if not session or not session["usage_events"]:
            return {"status": "usage_unavailable"}
        total = sum(session["cost"])
        normal, cached, output = session["tokens"]
        return {
            "status": "partial" if session["omitted"] or self.overflow else "ok",
            "estimated_jpy": yen(total),
            "input_jpy": yen(session["cost"][0]),
            "cached_input_jpy": yen(session["cost"][1]),
            "output_jpy": yen(session["cost"][2]),
            "tokens": {
                "uncached_input": normal,
                "cached_input": cached,
                "output": output,
                "total": normal + cached + output,
            },
            "source": "grok_code.api_request",
            "usage_events": session["usage_events"],
            "price_date": self.price["price_date"],
        }


def save_snapshot(usage, home):
    # Only derived amounts and counts leave memory. No session IDs or OTLP payloads.
    sid = usage.prompt[1] if usage.prompt else usage.latest
    report = usage.summary(sid)
    report["rows"] = list(usage.sessions[sid]["rows"]) if sid in usage.sessions else []
    report["updated"] = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S JST")
    with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as out:
        json.dump(report, out)
    try:
        os.replace(out.name, home / "oci-cost-last.json")
    finally:
        Path(out.name).unlink(missing_ok=True)


def show_snapshot(home):
    try:
        fd = os.open(home / "oci-cost-last.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            data = json.loads(source.read(16384))
        if data["status"] == "usage_unavailable":
            print("このセッションの使用量はまだ取得できていません。")
            return
        counts = data["tokens"]
        label = "記録済み分のみ" if data["status"] == "partial" else "記録済み分"
        # Older snapshots used "requests" for the same event counter.
        events = data["usage_events"] if "usage_events" in data else data["requests"]
        lines = [
            f'OCI 推論料金の概算（税別・{label}） {data["estimated_jpy"]}',
            f'集計更新 {data["updated"]}  価格基準日 {data["price_date"]}',
            f'通常入力 {counts["uncached_input"]:,}  {data["input_jpy"]}',
            f'キャッシュ済み入力 {counts["cached_input"]:,}  {data["cached_input_jpy"]}',
            f'出力 {counts["output"]:,}  {data["output_jpy"]}',
            f'合計 {counts["total"]:,} トークン  使用量イベント {events}件',
            "直近の使用量イベント最大20件（受信順・API呼び出し回数は不明）",
            " No.     通常入力   キャッシュ入力     出力      概算",
        ]
        for number, normal, cached, output, amount in data["rows"]:
            lines.append(f"{number:4d} {normal:12,d} {cached:14,d} {output:10,d}  {amount}")
        if any(not line.isprintable() for line in lines):
            raise ValueError
        print(*lines, sep="\n")
    except FileNotFoundError:
        print("料金の記録がありません。更新後に grok を起動して質問してください。")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        sys.exit("料金の記録を読み取れません。")


def attributes(values):
    result = {}
    for item in values:
        kind = item.value.WhichOneof("value")
        if kind in ("string_value", "int_value"):
            result[item.key] = getattr(item.value, kind)
    return result


def start():
    # This site directory is dedicated to opentelemetry-proto and its dependency.
    sys.path.insert(0, "/runtime/oci-cost-deps")
    from google.protobuf.message import DecodeError
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

    with open("/runtime/oci-cost-rates.json", encoding="utf-8") as source:
        price = json.load(source, parse_int=Decimal, parse_float=Decimal)
    usage = Usage(price)
    home = Path(os.environ["GROK_HOME"])

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", content_type="application/x-protobuf"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/oci-cost":
                self.reply(404)
                return
            self.reply(200, json.dumps(usage.report(), ensure_ascii=False).encode(), "application/json")

        def do_POST(self):
            if self.path != "/v1/logs" or self.headers.get_content_type() != "application/x-protobuf":
                self.reply(415)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("Invalid content length")
                request = ExportLogsServiceRequest.FromString(self.rfile.read(length))
            except (DecodeError, ValueError):
                self.reply(400)
                return
            previous = (len(usage.seen), usage.prompt, usage.overflow)
            for resource in request.resource_logs:
                resource_fields = attributes(resource.resource.attributes)
                for scope in resource.scope_logs:
                    for record in scope.log_records:
                        fields = {**resource_fields, **attributes(record.attributes)}
                        fields.setdefault("event.name", getattr(record, "event_name", "") or record.body.string_value)
                        usage.record(fields, record.time_unix_nano or record.observed_time_unix_nano)
            if previous != (len(usage.seen), usage.prompt, usage.overflow):
                try:
                    save_snapshot(usage, home)
                except OSError:
                    print("料金の記録を保存できません。", file=sys.stderr)
            # An empty ExportLogsServiceResponse encodes to zero bytes.
            self.reply(200)

    return HTTPServer(("127.0.0.1", 18081), Handler)


if __name__ == "__main__":
    show_snapshot(Path(sys.argv[1]))
