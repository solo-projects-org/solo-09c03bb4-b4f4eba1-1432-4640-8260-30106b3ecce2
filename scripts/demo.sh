#!/usr/bin/env bash
# 一键启动 Docker Compose、播种样例、运行 HTTP 端到端自测。
# 用法：./scripts/demo.sh            （构建并启动 + 播种 + 自测，容器保持运行）
#       ./scripts/demo.sh --down    （停止并移除容器）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ "${1:-}" == "--down" ]]; then
  echo "==> 停止并移除容器"
  docker compose down
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker 命令。请先安装 Docker / Docker Compose，或按 README 用本地 Python 运行。"
  exit 1
fi

echo "==> [1/5] 构建镜像并启动服务（docker compose up -d --build）"
docker compose up -d --build

echo "==> [2/5] 等待 /healthz 就绪"
ready=0
for i in $(seq 1 60); do
  if docker compose exec -T web python -c \
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" \
      >/dev/null 2>&1; then
    echo "    服务已就绪（第 ${i} 次探测）"
    ready=1
    break
  fi
  sleep 2
done
if [[ "$ready" -ne 1 ]]; then
  echo "服务在 120 秒内未就绪，最近日志："
  docker compose logs --tail=80 web
  exit 1
fi

echo "==> [3/5] 重置并灌入样例数据（换表 + 交接全链路）"
docker compose exec -T web python scripts/seed_demo.py --reset

echo "==> [4/5] 运行 HTTP 端到端自测"
docker compose exec -T web python scripts/selftest_http.py

echo "==> [5/5] 演示换表与航次操作同时提交（并发一致性）"
docker compose exec -T web python scripts/concurrency_demo.py

cat <<'EOF'

====================================================================
 试跑完成：
   操作网页      http://localhost:8000
   仪表盘        http://localhost:8000/
   换表流程      http://localhost:8000/switches
   交接记录      http://localhost:8000/handovers
   水尺表        http://localhost:8000/tables
   单舷查数      http://localhost:8000/lookup

 并发演示：docker compose exec -T web python scripts/concurrency_demo.py
 停止：./scripts/demo.sh --down   （数据库在宿主 ./data/metrology.db）
====================================================================
EOF
