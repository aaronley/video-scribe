#!/usr/bin/env bash
set -euo pipefail

export PYTHONIOENCODING="utf-8"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -n "${VIDEO_SCRIBE_DATA_ROOT:-}" ]; then
    WORK_ROOT="$VIDEO_SCRIBE_DATA_ROOT/work"
    OUTPUT_ROOT="$VIDEO_SCRIBE_DATA_ROOT/output"
else
    WORK_ROOT="$SCRIPT_DIR/data/work"
    OUTPUT_ROOT="$SCRIPT_DIR/data/output"
fi

mkdir -p "$WORK_ROOT" "$OUTPUT_ROOT"

if [ -d "$SCRIPT_DIR/bin" ]; then
    export PATH="$SCRIPT_DIR/bin:$PATH"
fi

if command -v video-scribe-studio >/dev/null 2>&1; then
    exec video-scribe-studio --work-root "$WORK_ROOT" --output-root "$OUTPUT_ROOT" "$@"
fi

if command -v video-scribe >/dev/null 2>&1; then
    exec video-scribe ui --work-root "$WORK_ROOT" --output-root "$OUTPUT_ROOT" "$@"
fi

if command -v uv >/dev/null 2>&1; then
    exec uvx video-scribe ui --work-root "$WORK_ROOT" --output-root "$OUTPUT_ROOT" "$@"
fi

echo ""
echo "============================================================"
echo "  Video-Scribe Studio - 未检测到运行环境 / Runtime Not Found"
echo "============================================================"
echo "  未找到 video-scribe-studio、video-scribe 或 uv。"
echo "  Could not find video-scribe-studio, video-scribe, or uv on PATH."
echo ""
printf "是否立即自动安装 uv 并启动? / Install uv automatically and launch? [y/N]: "
read -r INSTALL_UV || INSTALL_UV=""

case "$INSTALL_UV" in
    y|Y|yes|YES)
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
        if command -v uv >/dev/null 2>&1; then
            exec uvx video-scribe ui --work-root "$WORK_ROOT" --output-root "$OUTPUT_ROOT" "$@"
        fi
        echo ""
        echo "uv 已安装，请重新双击本脚本启动。"
        echo "uv was installed. Please double-click this script again to launch."
        ;;
    *)
        echo ""
        echo "已取消。/ Cancelled."
        ;;
esac

printf "按回车键退出... / Press Enter to exit..."
read -r _ || true
