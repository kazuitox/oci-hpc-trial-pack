"""Read the Controller's full snapshot or a compact, read-only operating summary."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sys

JST = timezone(timedelta(hours=9))
STAMP = "%Y-%m-%d %H:%M:%S JST"
SAVED = Path("live-status/status.json")
SOCKET = "/run/oci-hpc-ai/status.sock"


def live():
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(39)
        client.connect(SOCKET)
        with client.makefile("rb") as stream:
            return json.load(stream)


def counts(section, key):
    values = section.get(key)
    if (section.get("status") == "OK" and isinstance(values, dict)
            and all(type(n) is int and n >= 0 for n in values.values())):
        return Counter(values)
    return None


WAIT_REASONS = {
    "Priority": "優先度の高いジョブの順番待ち",
    "Resources": "計算に必要な資源の空き待ち",
    "Dependency": "先行ジョブの条件が満たされるのを待っています",
    "ReqNodeNotAvail": "指定された計算ノードが利用できません",
    "BeginTime": "指定された開始時刻を待っています",
    "Licenses": "ライセンスの空き待ち",
    "JobHeldUser": "利用者が保留中",
    "JobHeldAdmin": "管理者が保留中",
}


def build_progress(cron, stage):
    # Prefer the latest build phase over the earlier scheduler observation.
    phases = {
        "INITIALIZING": "増設の準備を始めました",
        "CREATING": "計算ノードの増設が進んでいます",
        "CONFIGURING": "計算ノードの初期設定を進めています",
        "APPLY_COMPLETE": "構築処理が完了しました",
        "ERROR_OBSERVED": "増設中にエラーの記録がありました",
    }
    if stage in phases:
        return phases[stage]
    if cron == "BUILD_STARTED":
        return "増設が始まりました"
    return "増設の依頼があり、進み具合は未確認です"


def summarize(data, now, saved=False):
    when = datetime.fromisoformat(data["collected_at_utc"].replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("missing timezone")
    age = (now - when).total_seconds()
    fresh = 0 <= age <= 120
    result = {"時点": when.astimezone(JST).strftime(STAMP)}
    if saved:
        result["資料"] = "定期集計"
    if not fresh:
        result["注意"] = "過去の記録または時刻不整合。現在の状態は未確認"

    jobs, nodes = data.get("jobs", {}), data.get("nodes", {})
    queue = counts(jobs, "by_state")
    slurm = counts(nodes, "by_state")
    cloud = counts(data.get("oci", {}), "dynamic_instances_by_state")
    auto = data.get("autoscaling", {})
    if queue is None:
        result["ジョブ"] = "未確認"
    else:
        result.update(実行中=queue["RUNNING"], 待機=queue["PENDING"])
        if queue["PENDING"]:
            reasons = counts(jobs, "pending_by_reason") or {}
            known = {WAIT_REASONS[k]: n for k, n in reasons.items() if k in WAIT_REASONS and n}
            if known:
                result["確認できた待機理由"] = known
        other = {("未分類" if k == "OTHER" else k): n for k, n in queue.items()
                 if k not in ("RUNNING", "PENDING") and n}
        if other:
            result["その他ジョブ"] = other
    idle = slurm["idle"] if slurm is not None else None
    result["全体が空いているノード数"] = idle if idle is not None else "未確認"
    if slurm is not None:
        labels = {"mixed": "一部を使用中", "allocated": "割り当て済み"}
        other = {labels.get(k, k): n for k, n in slurm.items() if k not in ("idle", "future") and n}
        if other:
            result["その他のノード数"] = other
    starting = 0
    if cloud is None:
        result["OCI動的ノード"] = "未確認"
    else:
        starting = cloud["PROVISIONING"] + cloud["STARTING"]
        result["OCI起動済み"] = cloud["RUNNING"]
        if starting:
            result["起動中"] = starting
        if cloud["TERMINATING"]:
            result["削除中"] = cloud["TERMINATING"]
        other = {k: n for k, n in cloud.items()
                 if k not in ("PROVISIONING", "STARTING", "RUNNING", "TERMINATING") and n}
        if other:
            result["OCIその他"] = other

    # Log evidence describes requests, never additional instances.
    builds = auto.get("builds", [])
    evidence = Counter()
    uncertain = auto.get("status") != "OK"
    for build in builds:
        number = build.get("requested_nodes")
        if type(number) is not int or number < 1:
            uncertain = True
            continue
        evidence[(build["cron"], build["create_log"])] += number
    if evidence:
        result["増設状況"] = [
            {"要求台数": n, "進み具合": build_progress(cron, stage)}
            for (cron, stage), n in evidence.items()
        ]
    if uncertain:
        result["増設記録"] = "一部未確認"
    if not fresh:
        return result

    if starting:
        result["進捗"] = f"計算ノードを{starting}台起動中。初期設定完了後に利用可能"
    if any(stage == "ERROR_OBSERVED" for _, stage in evidence):
        result["注意"] = "作成ログにエラー記録あり。現在の成否は要確認"

    if slurm is None or cloud is None:
        return result
    if idle:
        if (cloud["TERMINATING"] or cloud["RUNNING"] < idle or "注意" in result
                or not set(cloud).issubset({"RUNNING", "STARTING", "PROVISIONING"})):
            return result
        cleanup = nodes.get("idle_cleanup", {})
        groups = cleanup.get("groups", []) if cleanup.get("status") == "OK" else []
        remaining = None
        if groups:
            first = min(groups, key=lambda g: g["remaining_seconds"])
            remaining = first["remaining_seconds"]
            result["最初の削除判定"] = {
                "台数": first["nodes"], "採取時点の残り秒": remaining,
                "対象時刻": first["eligible_at_jst"],
            }
        if remaining is not None and remaining <= age:
            result["案内"] = "削除判定の時刻に到達。利用可否は再確認が必要"
        elif (queue is not None and not queue["PENDING"]
              and set(slurm).issubset({"idle", "future", "allocated", "mixed"})):
            result["案内"] = "今なら条件の合う1台のジョブは起動待ちなしで開始できる見込み"
    elif slurm["future"] and sum(slurm.values()) == slurm["future"]:
        if starting:
            result["案内"] = "起動と初期設定の完了までジョブは待機"
        elif cloud["TERMINATING"]:
            result["案内"] = "自動縮退による片付け中の可能性あり。空きなし"
        elif cloud["RUNNING"]:
            if (not uncertain and len(evidence) == 1 and sum(evidence.values()) == cloud["RUNNING"]
                    and next(iter(evidence))[1] in {"INITIALIZING", "CREATING", "CONFIGURING"}):
                result.pop("増設状況")
                result["案内"] = (f"計算ノードは{cloud['RUNNING']}台起動しました。"
                                "現在はジョブを受け付けるための準備を進めています。")
            else:
                result["案内"] = "計算ノードは起動済みですが、まだ計算を受け付けられる状態か確認できていません"
        elif (not sum(cloud.values()) and not uncertain and not evidence
              and queue is not None and not auto.get("locked_workspaces_by_marker")):
            if not sum(queue.values()):
                result["案内"] = "計算ノード0台の自動増設待機。条件の合うジョブを投入すると起動と初期設定の完了まで待機"
            elif queue["PENDING"] and not queue["RUNNING"]:
                result["案内"] = "計算ノード0台。増設が必要なジョブは起動と初期設定の完了まで待機"
    return result


def brief():
    for saved in (False, True):
        try:
            data = json.loads(SAVED.read_text(encoding="utf-8")) if saved else live()
            return summarize(data, datetime.now(timezone.utc), saved)
        except (OSError, ValueError, KeyError, AttributeError, TypeError, OverflowError):
            continue
    return {"状態": "照会と定期集計を取得できず、現在の状態は未確認"}


if __name__ == "__main__":
    if sys.argv[1:] == ["--brief"]:
        print(json.dumps(brief(), ensure_ascii=False, separators=(",", ":")))
    elif not sys.argv[1:]:
        print(json.dumps(live(), indent=2))
    else:
        sys.exit(2)
