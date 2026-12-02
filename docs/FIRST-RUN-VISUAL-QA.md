# 首次设置视觉验收

本次在云端 Linux 的真实 Chrome 窗口运行 Slim HUD，通过实际点击与输入完成六屏检查。桌面视口 1180 × 756 CSS 像素；另以普通窗口缩放及页面缩放检查 400 × 592 和 333 × 493 CSS 像素。窄屏结果不等于 iPhone / Android 真机验收。

## 已验证

- 欢迎、模型、首条回复、语音、微信、完成页均可进入，返回和菜单重开设置正常。
- 模型失败提示出现并保留表单，修正后可保存；为走通页面使用 loopback 模拟供应商，回复明确标为视觉验收模拟回复，没有验证真实云端模型。
- 公众号二维码显示，额度领取按钮保持开发中及禁用状态。（❌ 已在 Round 2 被真实三步领取区块替代，勿再采信「开发中」口径，见文末本轮记录。）
- 完成页提示实际语音回执与微信账号仍需核验。
- 核心亮起计算样式为 0.85s，页面转场为 0.22s；已采集实际桌面帧并按时间戳生成约 7 秒操作录制。
- 400 / 333 CSS 像素下页面宽度分别等于视口宽度，没有横向页面溢出；底部操作栏分别位于 y=553 / y=458，均在视口范围内。
- 修改后的模型操作在处理中同时锁定输入框，避免提交期间更改字段造成保存反馈与表单不一致。

## 实机发现并修复

1. 长内容把「继续」推到滚动区域底部。改为内容区滚动、头部和操作栏保留；窄屏主要按钮简化为「继续」。
2. 主按钮悬停时继承深背景而保留深字色。增加明确的主按钮悬停前景与背景组合。
3. 本机模式的桥接输入框被 input 的 display 样式重新显示。增加作用于设置面板内部的 hidden 规则；实测隐藏字段宽度为 0，切换桥接后正确显示。
4. 错误提示可能落在当前内容视野之外。反馈变化时滚动到反馈，并在换步骤时恢复内容起点。
5. 程序化聚焦标题出现整行矩形边框。保留标题焦点语义，去除标题装饰边框；交互控件保留焦点可见样式。

## 限制

- 此浏览器的 WebGL 不可用，原 HUD 三维核心无法验证；本次首次设置的 CSS 核心及转场实际可显示。（❌ 该限制已在 Round 2 推翻：VM202 本机 SwiftShader WebGL 实机验收通过，见文末；原结论仅适用于当时的云端浏览器。）
- 未访问真实麦克风、云端语音或微信账号，没有发出微信消息。真实语音与设备能力仍待实机联调。
- 减少动态效果的 CSS 规则保留，本次没有切换操作系统对应偏好，不能宣称此模式已通过实机验收。
- 录制和截图保留在任务交付中，未把二进制证据加入公开源码。

## 真实模型补充验证

已用用户授权提供的兼容接口和测试密钥验证 `gpt-5.6-luna`。模型目录、真实对话和工具调用探测通过；Atlas 执行器实际调用 `host_read_file` 读取公开仓库的 `GLOSSARY.md` 前三行，工具成功且模型正确概括了标题。服务重启后配置仍有效，HUD WebSocket 流式返回预期测试标记 `ATLAS-LUNA-LIVE-OK`。

该云端环境需启用现有的 `ATLAS_MODEL_TRUST_ENV_PROXY=1` 选项使用环境出站代理。模型密钥只保存在部署主机的 0600 运行配置中，不在源码、测试或本记录内。真实语音和微信设备验收状态不变。

## 声环形态过渡修复

用户指出 ∞ 返回圆环时像一条切开后拧回去的带子。仅检查首尾接缝连续，不能判定整个形变通过。第一版修复（`01af0c9`）虽统一了运动相位，仍直接混合圆环和有向 ∞ 的粒子位置：左半圈在中途反转，横截面几乎塌缩为零。该版本的视觉通过判断撤回；上一轮左右对比视频还存在离屏渲染上下文混用，已作废并重做。

最终实现 `hud/js/cores/halo.js`：

- 两层共用逐帧积分的 `uFlowPhase`；角度、音波坐标及颜色保持周期连续。
- 用同一条闭合轮廓从圆环经收腰形态变成 ∞，保持上下半圈的点序。中心保留小于带宽的平滑窄颈，避免在左端制造尖点或翻折。
- 沿当前轮廓的法线布置横截面，只混合带宽。内圈和外层使用同一轮廓、同一组圆环半径，不再让两套相反方向的横截面互相抵消。
- 资源版本更新为 `halo-morph2`。

### 本轮验收

1. **圆环闭合：通过离屏几何检查。** 检查角度首尾、半圈及中心收腰处，含相位取模与残余音波权重，位置和颜色均连续。
2. **∞ → 圆环：通过本轮逐帧渲染检查。** 新版从中心展开成闭合圆环，关键帧没有旧版左侧尖点、翻折和切开的带子感。
3. **持续运行再切换：通过回归检查。** 模拟 240 秒思考后切换空闲、聆听、说话和思考，验证相位连续。

新增 [实际 GLSL 图形回归](../tests/graphics/README.md)，使用 Mesa EGL / llvmpipe 和 transform feedback 读取项目原始着色器输出。每个形变采样 720 个方位、101 个进度和 4 个动画相位，测量同一粒子横截面的两侧（宽度坐标 0.05 / 0.95）：

| 指标 | 第一版修复 | 本次修复 |
| --- | ---: | ---: |
| 最窄横截面（世界单位） | 0.0001825 | 0.1391267 |
| 半圈点序反转 | 约 42% 进度出现 | 未出现 |

同一套新回归在第一版源文件上 **2 项失败、1 项通过**，在最终源文件上 **3 项通过**，能识别旧版实际缺陷。Web **175 项通过**，TypeScript / Vite 构建通过。

本轮在一个共享 EGL 上下文中分别编译两版着色器，使用独立材质与帧缓冲，避免视频取证混用；已检查相同状态时序下的关键帧，交付约 4.7 秒的 **1/3 速度** 对比及定格帧。媒体未加入公开源码。

本次重新访问了实际 `/hud/`：Chrome 返回 `GL_VENDOR = Disabled`、`Error creating WebGL context`，画面没有三维核心。因此本轮通过范围是实际着色器的离屏几何与形变验证，不是浏览器 WebGL、辉光后处理或设备帧率验收。（Round 2 注：浏览器 WebGL 实机验收已在本机补齐，见下节。）

## Round 2：$1 体验 Key 领取链路 + WebGL 实机视觉验收

验收环境：VM202 本机无头 Chromium（Playwright 1.65.2 / chromium-1255），启动参数 `--use-gl=angle --use-angle=swiftshader-webgl --enable-unsafe-swiftshader`。**真实 WebGL 上下文创建成功**：`UNMASKED_RENDERER = ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)`，`HUD_GRAPHICS_AVAILABLE = true`，无 `graphics-limited` 降级。上一节「WebGL 不可用」的限制就此推翻（原结论仅适用于当时的云端浏览器）。

### 体验 Key 领取链路（真实端口 HTTP + 浏览器双重验证）

- 本地 mock 上游（`atlasTrialStatus` / `atlasTrialClaim` + OpenAI 兼容探测端）与 Workbench Slim 真实端口联调：未扫码 → `need_wechat_scan`；服务端 HMAC 签名激活 + 未点小程序 → `need_miniprogram_click`；点击后一键领取 → 服务端对话/工具探测 → 0600 原子保存 → 仅脱敏响应（`sk-t****cdef`）。浏览器伪造的 openid / api_key / base_url / quota 全部被忽略，上游只收到服务端验签身份。
- 向导三步区块截图：`shot-trial-step1-need-scan.png`（① current + 公众号二维码 + 可用扫码按钮，无「开发中/禁用」占位）、`shot-trial-step2-need-mp.png`（① done ② current + 诚实提示）、`shot-trial-step3-claimed.png`（绿色成功面板 + 脱敏 Key / 模型 / $1 / 地址）、`shot-trial-step3-first-reply.png`（2.6s 自动进入「首条真实回复验证」）。
- 窄屏 320×568、393×852 与短屏 393×490：`document.scrollWidth == innerWidth`，shell 无横向溢出，footer 在视口内；按钮焦点 outline 3px solid 可见；领取处理中全部输入锁定。
- **实机发现并修复**：步骤状态类 `done` 与 `hud.css` 全局 `.done{flex-direction:column}`（数据看板样式）冲突，已完成步骤徽章与文字竖排换行；重命名为 `trial-done` / `trial-current` 后重拍确认同行布局。

### WebGL 3D 声环实机关键帧（逐张看图核验）

| 截图 | 形态与判定 |
|---|---|
| `shot-webgl-idle.png` | 闭合彩色粒子圆环：粒子带有可见宽度，无左侧翻折、无横截面塌缩，极光色系 + 星空背景 |
| `shot-webgl-thinking.png` | ∞ 双瓣闭合轮廓，中心平滑窄颈，彩色丝带连续 |
| `shot-webgl-return-idle.png` | 回收中途（~420ms）关键帧：轮廓仍闭合，无尖点 / 翻折 / 塌缩 |
| `shot-webgl-return-idle-settled.png` | 回收完成的闭合圆环，与 idle 一致 |
| `shot-webgl-speaking.png` | 水平多色声波：振幅瓣 + 基线丝连续（两端细线为设计内 tip 包络，非塌缩） |

控制台错误 0、页面异常 0、失败请求 0。离屏几何回归（`tests/graphics`，Mesa EGL / llvmpipe + transform feedback）同轮 **3 项通过**：最窄横截面宽度、半圈点序不反转、接缝闭合。

### 方案 C 云端资产站联调

- `/home/codex/atlas-cloud-assets/holo_samples/` 7 套资产完整，sha256 与 `holo_catalog.json` 全部匹配。
- `scripts/asset_hub_server.py` + Workbench 真实端口联调：`/catalog.json` 返回 7 模型；6 套云端模型逐一凭 `X-Atlas-OpenID` 解锁下载、sha256 校验落盘缓存、`show_by_stem` 全部从缓存渲染加载；无 openid 下载 403。验证完临时进程全部清理，无残留。

### 证据与边界

- 截图与总结：`/tmp/atlas-dsh-qa/`（11 张 PNG + `visual-summary.json`，不进 git）。
- 体验链路使用本地 mock 上游；`lionbao.com` 生产接口待站长部署（契约与部署命令见 [LIONBAO-TRIAL-INTEGRATION.md](LIONBAO-TRIAL-INTEGRATION.md)）。本轮未操作真实微信扫码 / 小程序点击（无真微信设备），激活记录经服务端签名接口写入。
- 声环验收为 SwiftShader 软件渲染关键帧，非真机 GPU 帧率验收；真实麦克风、语音与微信设备验收状态不变。

## Round 3：RonDesignLab Tactile Glass 质感重塑

按 `/tmp/dsh-atlas-ui-redesign.md` 与 6 张 RonDesignLab 参考图（`/tmp/atlas-ui-refs/`）重塑引导六屏与 HUD 全部玻璃组件：黑曜石底 `#060608` / 烟熏玻璃 `rgba(18,18,22,.50)`、方向性 1px 高光切边（`mask-composite: exclude`）、容器内 3% `feTurbulence` 微噪点子层（overlay）、顶角柔光箱扫光、纯白 `#FFFFFF` 主 CTA 与选中胶囊、Soma 酸柠 `#D8E074` 语义点；零原生彩色 Emoji（🦁/✅/🔒//⚡ 全部换 1.5px 单色细线 SVG）；PIL 从横幅裁出纯白方正二维码 `hud/assets/shibao-qr-square.png`（原横幅保留给 README）。资源版本 bump `tactile1`。`hud/js/cores/halo.js` 未改动。

- 功能契约补齐：`web/src/first-run.test.ts` 基线即失败（断言 `公众号体验额度` 分段与 `小程序领取…` gated 入口），本轮 onboard.js 按该契约实现第三分段文案与禁用领取入口（`data-unavailable` 保证处理中锁定后仍禁用）；`$1 体验 Key` 作为三步区块标题保留。
- 截图与挑刺迭代：`/tmp/atlas-ui-redesign-qa/`（8 张 PNG + `visual-summary.json` + 隔离实验探针，不进 git）。逐张对照参考图修掉：trial 首屏 CTA 被折线遮罩（改 QR 卡与操作列并排）、记忆浮卡与大脑窗重叠（brain-open 时左置收窄）、附件图标实心糊块（改细线）、gate 加载态死黑（改白底深色 spinner）。
- **SwiftShader 合成伪影归因**：全屏截图时若带 `transform` + `backdrop-filter` 容器边缘落在 256px 合成 tile 缝 ±8px 内（1440×900@2x 的大脑窗），软件渲染会出现噪点镶边；clip 局部截图与交互渲染均干净（探针 `iso-asis.png`）。属渲染器截图路径伪影，非 CSS 缺陷。大脑窗全视图改用避开 tile 缝的 1424×920 桌面视口拍摄；transform 容器（brain/statsHolo）切边改 1px 方向性内阴影、噪点子层改 normal 混合以消除 readback 竞态。
- 本轮测试：pytest 93 passed / 1 skipped，`go test ./internal/...` 40 包 ok，`node --check` 全过，web vitest 31 文件 / 181 项全过（含基线失败的 first-run）。控制台 0 报错、页面 0 异常；WebGL `ANGLE (SwiftShader)` 真实上下文、无 graphics-limited 降级；393×760 无横向溢出、操作坞在视口内；拆解库 7 卡 6 锁。
