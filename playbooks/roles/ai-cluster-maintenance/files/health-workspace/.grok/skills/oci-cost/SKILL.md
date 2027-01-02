---
name: oci-cost
user-invocable: true
description: このセッションで記録済みの OCI Generative AI 推論料金を円で概算表示する。/oci-cost で呼び出す。
---

# OCI のセッション料金の概算

次の読み取り専用コマンドを実行して、結果を日本語で表示する。

`/runtime/status-python -I -B .grok/skills/oci-cost/scripts/current_cost.py`

- ok のときは estimated_jpy を変更せず「このセッションの OCI 推論料金の概算」として表示する。通常入力・キャッシュ済み入力・出力は、結果の tokens にある実測件数と円額を並べる。tokens.total を合計トークン数として示す。usage_events の値を「使用量イベント○件」と表示し、実際の推論API呼び出し回数は不明と明記する。価格基準日と、Grok Build の API 使用イベントに基づく旨を添える。Context usage の表示値で置き換えない。
- partial は「記録済み分の概算」と明示する。unknown は、円額を推測せず計測が確認できない旨を伝える。
- 対象はこの Grok 起動中に計測できた当該セッションの使用量イベント。以前の起動分や、現在の回答を生成してまだ記録されていない料金は含まない。OCI 公開円建て単価による税別概算。実際の計上額は OCI Cost Analysis で確認できる。
- 他のセッションのデータを探したり、会話の文章からトークン数を推測したりしない。
