# 我的 iOS 源（SideStore / LiveContainer 自建源）

一个自维护的侧载应用源：**一份 `apps.json` 清单 + 若干 IPA + 图标**，放在 GitHub Pages 上；
手机端在 SideStore 或 LiveContainer 里加一次源地址，之后每次上游发新版，
GitHub Actions 会自动下载、发布、更新清单，手机上「下拉刷新」就能装到新版。

设计思路来自「SideStore 自建源」那套流程，核心三点：

| 要点 | 做法 |
|---|---|
| 清单 | `store/apps.json`，字段对齐 LiveContainer 官方源（含 `appPermissions`、`releaseChannels` 同级结构） |
| 安装包 | 托管在 **GitHub Release 资产**（规避 Pages 单文件 100MB / 站点 1GB 限制） |
| 图标 | `store/icons/*.png` 512×512（LiveContainer 用官方 1024 图标，其余从 IPA 抽取后放大） |

---

## 一、目录结构

```
ios-source/
├── config/
│   ├── sources.json          # 源定义：应用清单 + 上游仓库 + 图标 + 权限声明
│   └── state.json            # 已发布版本 + 上游游标（避免重复下载）
├── store/                    # ← 这个目录就是 GitHub Pages 的站点根
│   ├── apps.json             #   源清单（客户端读的就是它）
│   └── icons/                #   图标
├── packages/                 # 本地种子 IPA（首次发布 / 手动维护的应用）
├── scripts/
│   ├── source_tool.py        # 维护工具：meta / plan / sync / verify / bootstrap
│   └── make_assets.py        # 图标素材生成（macOS，用 sips 处理 CgBI PNG）
└── .github/workflows/
    ├── update-source.yml     # 定时同步 + 部署 Pages + 线上校验
    └── refresh-assets.yml    # 手动重生成图标素材
```

## 二、手机上怎么用

**SideStore**：Sources 页签 → 右上角 `+` → 粘贴

```
https://Gathin23.github.io/ios-source/apps.json
```

**LiveContainer**：Sources 页签 → `+` → 同一个地址。
若版本没有 Sources 入口，用 Safari 打开：

```
livecontainer://sources?url=https://Gathin23.github.io/ios-source/apps.json
```

> 合格判据只有一条：**手机关掉 Wi-Fi 用流量能打开这个地址**。局域网地址、http、自签证书都会让客户端一直转圈。

## 三、定时更新是怎么跑的

`update-source.yml` 每天 **12:23（北京时间）** 触发，也可以手动触发（可勾「强制重新检查」）：

1. **update** — 拉取各上游仓库的最新 Release → 有新资产就下载 → 读出 IPA 里的
   `bundleIdentifier / version / buildVersion / 最低系统版本 / 体积` → 上传成本仓库的
   Release 资产 → 把新版本插到清单 `versions` 数组**最前面** → 顶层 `downloadURL` 指向新包 →
   提交清单 → 上传 Pages 制品
2. **deploy** — 部署 GitHub Pages
3. **verify** — 重新请求线上清单、6 个图标、每个 App 的下载地址，确认都是 200 且体积与清单一致

清单里的 `versions` 顺序是**新到旧**，客户端把第一条当最新版；
`size` 是**字节数**（不是 MB），差几个字节会导致安装中途失败；
每个 App 顶层的 `downloadURL` 不能省（只写在 `versions` 里 SideStore 会判清单无效）。

## 四、命令行用法

```bash
# 读一个 IPA 的元数据
python3 scripts/source_tool.py meta ~/Downloads/Opaline_1.12.0.ipa

# 只看上游有什么更新（不写文件、不下载大包）
python3 scripts/source_tool.py plan

# 同步：发布新版本 + 更新清单（需要 GITHUB_TOKEN）
GITHUB_TOKEN=xxx python3 scripts/source_tool.py sync
GITHUB_TOKEN=xxx python3 scripts/source_tool.py sync --force   # 忽略游标强制重查

# 校验线上清单与下载地址
python3 scripts/source_tool.py verify --base-url https://Gathin23.github.io/ios-source

# 用 packages/ 里的本地包生成初始清单（不联网）
python3 scripts/source_tool.py bootstrap

# 重生成图标（macOS）
python3 scripts/make_assets.py
```

## 五、怎么加一个新应用

1. 把 IPA 放进 `packages/`；
2. 在 `config/sources.json` 的 `apps` 里加一条：

```json
{
  "id": "myapp",
  "name": "My App",
  "bundleIdentifier": "com.example.myapp",
  "developerName": "作者",
  "subtitle": "一句话介绍",
  "localizedDescription": "详细描述",
  "category": "utilities",
  "tintColor": "#0784FC",
  "icon": "myapp.png",
  "upstream": {
    "repo": "作者/仓库",          // 没有上游就写 null
    "tag": null,                  // null = 取 latest；固定 tag 就写 tag 名
    "assetPattern": "^MyApp_.*\\.ipa$"
  },
  "appPermissions": { "entitlements": ["com.apple.security.application-groups"] }
}
```

3. 跑 `bootstrap` 生成清单 → 提交 → 跑一次 `sync`（CI 里也会自动跑）；
4. 需要 App Group / Siri 之类权限的应用，务必在 `appPermissions.entitlements` 里声明，
   否则装得上但依赖共享容器的功能会坏。

## 六、几个已经踩过的坑

- **IPA 里的图标是 Apple 的 CgBI 编码 PNG**，通用解码器（包括 PIL）读不了，
  必须用 macOS 的 `sips` 转码——`make_assets.py` 已经处理好了。
- **上游包名不一致要当心**。比如 Wraithgram 社区上游的 bundle id 是
  `com.sanchizze.wraithgram`，和自建的 `com.yyq.wraithgram` 不是同一个 App，
  自动更新会导致装成另一个（数据对不上）。所以本源的 Wraithgram / SwiftSSH 走**手动维护**，
  等你自己的构建仓库稳定后再把 `upstream.repo` 填上即可（脚本会校验 bundle id，不匹配自动跳过）。
- **IPA 一律放 Release 资产**，别塞进 git 仓库：单文件超 100MB GitHub 会拒收。
  `packages/` 只放首次种子包。
- 免费 Apple ID 的自签应用**同时最多 3 个**，SideStore 自己算一个。

## 七、首次发布清单

1. 在 GitHub 新建公开仓库 `ios-source`（不要勾 README/LICENSE 初始化，本地已有内容）；
2. 推送代码后，到仓库 **Settings → Pages**，Source 选 **GitHub Actions**；
   （工作流里带了 `enablement: true`，多数情况下会自动开启）
3. 手动跑一次 `更新源` 工作流：它会把 `packages/` 的种子包发布成 Release 资产、
   更新清单、部署 Pages，最后 `verify` 校验三个地址是否 200；
4. 手机上加源刷新即可。
