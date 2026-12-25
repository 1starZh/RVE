# Security and trust boundaries

RVE is a development preview. Reports against the current source are welcome. There is no maintained stable release series yet.

## Reporting a problem

If the repository host offers private vulnerability reporting, use the **Security** tab to report an issue privately. Otherwise open an issue asking for a private contact channel. Leave out exploit details, secrets, private index URLs, internal paths and logs containing credentials until a private channel is available.

A useful private report includes the affected version or revision, operating system, a minimal configuration with synthetic data, the observed impact and a way to reproduce the problem safely.

## Running RVE

- Review the source of installers, project manifests, locks, local wheels and build inputs before using them. A digest verifies file contents against an expected value. The source of that value must also be trusted.
- Environment isolation controls package selection. A Python process, a build backend, an import probe or a cross-environment worker runs with the launching user's permissions. Review unfamiliar code before installing or executing it.
- Keep local interpreter paths and private package sources in `.rve/local.toml`. Inspect lock files and diagnostic output before sharing. Never commit credentials.
- Preview `rve clean` before adding `--yes`. Processes started independently by absolute path may not be visible to RVE.

## 中文说明

当前为开发预览版。如果仓库启用了私密漏洞报告，请通过 **Security** 页面私下联系维护者。否则请仅在公开的问题区索取私密联系方式，等待渠道确认后再提供版本、影响、脱敏配置和复现步骤。请勿公开凭证、内部地址、敏感日志或可利用的细节。

环境隔离只管理依赖选择。项目程序、构建脚本、导入检查和跨环境工作进程均以当前用户权限运行。请核对来源，将本地配置保存在 `.rve/local.toml`，共享前检查锁文件和诊断信息。
