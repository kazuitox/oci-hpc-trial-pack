# Controller とモデルのアクセス境界

管理者が Controller 側でバンドル済み採取スクリプトを実行し、生成された JSON だけを Grok Build 側の専用作業領域へ渡す。Grok Build は顧客ファイルシステムのマウントや Controller のシェル接続がない環境で実行する。このスタックでは Controller 上の専用ユーザー、名前空間、読み取り専用の作業領域を使う。親ディレクトリにも顧客データや顧客用のエージェント設定がある場所を使わない。

```bash
umask 077
sudo /usr/local/bin/oci-hpc-health-snapshot > oci-hpc-health.json
```

ログ切り分けが必要なら、確認済みの完全な cluster_id と、任意で Job ID・ログのローカル時刻範囲を指定する。以下は例。

```bash
umask 077
sudo /usr/local/bin/oci-hpc-health-snapshot \
  --cluster-id compute-1-hpc_202612282030 --job-id 123 \
  --since '2026-12-28 20:30:00' --until '2026-12-28 21:00:00' > oci-hpc-health.json
```

採取プロセスは Linux Bubblewrap の限定マウントで実行する。チェックに使うのは Slurm の設定ファイル2つ、必要なホスト解決設定と MUNGE ソケット、および指定対象に対応する `/opt/oci-hpc/logs/` の個別ファイルだけ。製品ツリー全体を公開しない。Python・Slurm の実行ファイルとランタイムライブラリは動作依存として読み取りマウントし、一時ファイルは専用 tmpfs に置く。顧客のホーム、共有 NFS、Slurm spool、顧客ジョブファイルや認証設定はマウントしない。任意のファイル指定、任意コマンド、任意のログディレクトリはこの入口から提供しない。

`scontrol` の実行は `show topology` と `show hostnames` に限定する。Slurm RPC に必要な接続を使う。汎用シェルや OCI API 呼び出しを公開しない。必要なら、OCI・Guard・ジョブ・空きIPの許可済み要約を別途追加する。採取結果が UNKNOWN の場合、非隔離の採取に切り替えない。

管理者が内容を確認し、送信を許可した場合のみ `sudo install -o hpcgrok -g hpcgrok -m 0600 oci-hpc-health.json /var/lib/oci-hpc-ai/workspace/oci-hpc-health.json` で配置する。主 Controller の opc で `grok` を使い、`/oci-hpc-health` に JSON を指定する。ランチャーの Bubblewrap でファイルとネットワークを分離する。分離できない場合は Grok Build の起動を中止する。Controller 上の顧客データに触れられるアカウントで Grok Build を起動しない。
