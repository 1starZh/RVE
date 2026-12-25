# Linux x86_64 一键安装与发行

普通用户在可信的源码仓库根目录或核验过的完整发行目录中运行 `source ./install.sh`，当前 Bash 即可使用 `rve`。也可用 `bash install.sh` 后新开终端。安装步骤和可选项见[首页](../README.md)。

## 构建离线安装包

在仓库根目录执行以下命令。输出目录必须尚不存在。

```bash
bash install.sh --build-bundle dist/rve-linux-x86_64
```

该命令只构建，不修改用户目录。构建机需要 Bash、curl、tar、gzip、sha256sum 和常用 Linux 基础命令。脚本从 [bootstrap.lock](bootstrap.lock) 第一行获取可重定位 CPython 运行时，其余行列出构建和安装使用的固定 wheel。每行记录 SHA-256 和 HTTPS 地址。更新版本时需独立核对上游校验值，重新构建并测试。构建只复制项目源码、打包配置、许可证和 README，在临时目录离线构建 wheel。setuptools 仅供构建使用。

安装器自动识别包含 `packaging/release.json` 的发行目录，校验自带的运行时和 wheel，不访问网络。分发时保留完整目录。工具的 Python 与项目 Python 独立，断网运行具体项目还需准备匹配的项目解释器和依赖。

如果已备好可信运行时和全部 wheel，可继续使用原构建接口。

```bash
python scripts/build_release.py --runtime "$runtime_archive" --wheels "$wheelhouse" --output "$bundle"
```

运行时为可重定位的 CPython 3.11 或更新版本的 tar.gz，包含 `bin/python3` 或 `python/bin/python3`。请使用专用 wheelhouse，只放入目标平台的 rve-robotics、uv、pip、packaging 和 tomlkit，各一个选定版本。构建器会拒绝额外的 wheel，避免将无关的本地包一同分发。若今后的运行依赖发生变化，需同步审查构建清单、安装校验和测试。

## 生成在线安装入口

发布者先确定归档的 HTTPS 地址，将完整地址写入 `RVE_ARCHIVE_URL`。该地址的文件名须以 `.tar.gz` 结尾。然后在仓库根目录执行以下命令。

```bash
python scripts/build_online_installer.py \
    --bundle dist/rve-linux-x86_64 \
    --url "$RVE_ARCHIVE_URL" \
    --output dist/online
```

生成器只写入新的本地输出目录。将生成的归档发布到所指定的地址，另行发布同目录生成的 `install.sh`。该脚本内嵌归档地址和 SHA-256，先核对再解压，最后调用离线安装器。仓库根目录的同名脚本依赖旁边的文件，不能直接通过管道执行。

发布前需要独立核验安装脚本的来源。归档摘要只能验证其与脚本一致。正式分发前应签署归档及脚本，并从独立可信渠道发布签名公钥指纹与验证说明。发布后，用户可将可信的在线入口地址设为 `RVE_INSTALL_URL`，执行以下命令。当前仓库尚未提供公开下载地址。

```bash
curl -qfsSL --proto '=https' --proto-redir '=https' "$RVE_INSTALL_URL" | bash
```

如需保留原有终端配置，将管道末尾改为 `bash -s -- --no-modify-path`。离线用户也可先使用 `gpg --verify "$release_signature" "$release_archive"` 验证归档签名，再解压运行安装器。

## 安装位置与复测

安装器将工具的 Python 和依赖存放在 `~/.local/share/rve/versions/`。版本与自检通过后，才将 `~/.local/bin/rve` 指向新版本。旧版本和其他同名工具不会被覆盖。默认 Bash 配置位于 `~/.bashrc` 的 `# >>> rve initialize >>>` 和 `# <<< rve initialize <<<` 标记间。遇到符号链接、硬链接或用户已修改标记块时会保留原文件并提示。安装器不操作各项目的 `.rve/` 和 `rve.toml`。

```bash
.venv/bin/python -I -m pytest -q tests/test_install.py tests/test_bash_setup.py tests/test_online_installer.py
```
