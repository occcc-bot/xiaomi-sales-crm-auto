#!/usr/bin/env python3
"""
跨智能体通用一键安装脚本 (支持 WorkBuddy / CodeBuddy / Claude Code / Antigravity / 通用 .agents)

用法：
  python install_skill.py                  # 自动检测本机已安装的智能体目录并部署（默认至少安装到 ~/.agents 与 ~/.workbuddy）
  python install_skill.py --target claude  # 指定安装到 ~/.claude
  python install_skill.py --target all     # 安装到全部主流智能体用户级目录
  python install_skill.py --crm-only --with-voice  # 另在 CRM 专用环境准备可选 SILK 解码
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

REPO_ROOT = pathlib.Path(__file__).resolve().parent
SKILL_SRC = REPO_ROOT / "skills" / "xiaomi-crm-daily"
AGENTS_SRC = REPO_ROOT / "agents"

HOME = pathlib.Path.home()
TARGETS = {
    "workbuddy": {"skills": HOME / ".workbuddy" / "skills", "agents": HOME / ".workbuddy" / "agents"},
    "codebuddy": {"skills": HOME / ".codebuddy" / "skills", "agents": HOME / ".codebuddy" / "agents"},
    "muse": {"skills": HOME / ".muse" / "skills", "agents": None},
    "claude": {"skills": HOME / ".claude" / "skills", "agents": HOME / ".claude" / "agents"},
    "agents": {"skills": HOME / ".agents" / "skills", "agents": HOME / ".agents" / "agents"},
    "antigravity": {"skills": HOME / ".gemini" / "config" / "skills", "agents": None},
}


def install_to(name: str) -> None:
    spec = TARGETS[name]
    spec["skills"].mkdir(parents=True, exist_ok=True)
    for skill_dir in sorted((REPO_ROOT / "skills").iterdir()):
        if not (skill_dir / "SKILL.md").is_file():
            continue
        if name == "muse" and skill_dir.name != "muse-cloud-followup":
            continue
        if name != "muse" and skill_dir.name == "muse-cloud-followup":
            continue
        dst_skill = spec["skills"] / skill_dir.name
        shutil.copytree(skill_dir, dst_skill, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if skill_dir.name == "xiaomi-crm-daily":
            (dst_skill / "references").mkdir(parents=True, exist_ok=True)
            for md in AGENTS_SRC.glob("*.md"):
                shutil.copy2(md, dst_skill / "references" / md.name)
        print(f"  ✓ [{name}] Skill 已安装 -> {dst_skill}")

    if spec["agents"] is not None:
        spec["agents"].mkdir(parents=True, exist_ok=True)
        for md in AGENTS_SRC.glob("*.md"):
            shutil.copy2(md, spec["agents"] / md.name)
        print(f"  ✓ [{name}] Subagents 已安装 -> {spec['agents']}")


def prepare_weflow_env() -> None:
    """自动检查并初始化 weflow-cli Python 虚拟环境，并补装免编译 SILK 解码包 silk-python。"""
    weflow_bin = shutil.which("weflow-cli.cmd" if os.name == "nt" else "weflow-cli")
    venv_dir = HOME / ".weflow-cli" / "venv"
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not venv_py.is_file() and weflow_bin:
        print("📦 正在初始化 weflow-cli Python 虚拟环境...")
        subprocess.run([weflow_bin, "setup", "--yes", "--non-interactive"], check=False)
    if venv_py.is_file():
        probe = [str(venv_py), "-c", "import pysilk, sys; sys.exit(not callable(getattr(pysilk, 'decode', None)))"]
        if subprocess.run(probe, capture_output=True).returncode != 0:
            print("🔊 正在为 weflow-cli 虚拟环境安装微信 SILK 语音解码库 silk-python...")
            subprocess.run([str(venv_py), "-m", "pip", "install", "silk-python"], check=True)
        print(f"  ✓ weflow-cli 运行与语音解码环境已就绪 -> {venv_dir}")
    elif weflow_bin:
        print("  ⚠ weflow-cli 虚拟环境未能自动创建，请手动执行: weflow-cli setup")


def prepare_voice() -> None:
    """只在 CRM 自己的 venv 内检测和安装可选解码器。"""
    home = pathlib.Path(os.environ.get('XIAOMI_CRM_HOME') or HOME / '.xiaomi-crm').expanduser().resolve()
    env = home / 'voice-venv'
    python = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if env.is_symlink() or env.resolve() != env:
        raise RuntimeError('CRM 语音环境不能是目录链接')
    if not python.is_file():
        subprocess.run([sys.executable, '-I', '-m', 'venv', str(env)], check=True)
    # 即使目录残缺也不能回退到当前解释器执行 pip。
    run = [str(python), '-I']
    verify = ('import os, sys; sys.exit(sys.prefix == sys.base_prefix or '
              'not os.path.samefile(sys.prefix, sys.argv[1]))')
    subprocess.run([*run, '-c', verify, str(env)], check=True)
    probe = [*run, '-c', 'import pysilk, sys; sys.exit(not callable(getattr(pysilk, "decode", None)))']
    if subprocess.run(probe, capture_output=True).returncode:
        subprocess.run([*run, '-m', 'pip', '--isolated', 'install', 'silk-python'], check=True)
        subprocess.run(probe, check=True)
    print(f'  ✓ CRM 本地语音解码已就绪 -> {env}')


def main() -> None:
    p = argparse.ArgumentParser(description="安装小米汽车微信销售 CRM 通用 Skill")
    p.add_argument("--target", default="auto", choices=["auto", "all", *TARGETS.keys()])
    p.add_argument('--crm-only', action='store_true', help='只部署 CRM 和子代理，不改动外部数据源环境')
    p.add_argument('--with-voice', action='store_true', help='在 CRM 独立 venv 中准备可选 SILK 解码（WAV 不需要）')
    args = p.parse_args()

    if args.target == "all":
        chosen = list(TARGETS.keys())
    elif args.target == "auto":
        chosen = [k for k, v in TARGETS.items() if v["skills"].parent.exists()]
        if "workbuddy" not in chosen:
            chosen.append("workbuddy")
        if "agents" not in chosen:
            chosen.append("agents")
    else:
        chosen = [args.target]

    for t in chosen:
        install_to(t)

    # 初始化本地 SQLite 数据库
    crm_script = SKILL_SRC / "scripts" / "crm_db.py"
    subprocess.run([sys.executable, str(crm_script), "init"], check=True)
    if not args.crm_only:
        prepare_weflow_env()
    if args.with_voice:
        prepare_voice()
    print("\n🎉 部署完成！可运行 start_dashboard.cmd（或 python skills/xiaomi-crm-daily/scripts/web_server.py --open）打开可视化面板。")


if __name__ == "__main__":
    main()
