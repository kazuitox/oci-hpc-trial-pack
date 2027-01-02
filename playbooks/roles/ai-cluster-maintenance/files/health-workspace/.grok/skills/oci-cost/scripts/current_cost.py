"""Read the cost collector in this Grok network namespace."""
import http.client
import json
import time

result = {"status": "unknown"}
for _ in range(10):
    client = http.client.HTTPConnection("127.0.0.1", 18081, timeout=2)
    try:
        client.request("GET", "/oci-cost")
        response = client.getresponse()
        if response.status != 200:
            break
        data = json.loads(response.read(16_384))
        if data["status"] in {"ok", "partial"}:
            result = data
            break
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        break
    finally:
        client.close()
    time.sleep(0.5)
print(json.dumps(result, ensure_ascii=False))
