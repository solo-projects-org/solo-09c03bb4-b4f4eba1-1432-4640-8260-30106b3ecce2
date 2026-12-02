#!/bin/sh
set -e

# 容器启动前确保 SQLite 数据目录存在（数据库文件由应用首次启动时自动初始化）
mkdir -p /app/data

exec "$@"
