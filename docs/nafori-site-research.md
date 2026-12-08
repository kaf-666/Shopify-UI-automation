# NAFORI 站点接入调研

> 2026-12-08 contract update: the current NAFORI Full suite uses two Direct
> samples (Color variant + plugin Size, and native Color + native Size), so it
> is 38 case executions for `both`; Readonly is back to 22. The historical 30/22
> results below are kept as the pre-change observation and are not current
> contract counts.

- 调研日期：2026-12-04
- 目标站点：<https://www.nafori.com/>
- 调研范围：只读 DOM / 页面能力 / 访问策略 / 本地试跑 / CI 接入。CI 代码在 PR #36；Nafori 的 Jenkins Readonly/Full 任务已创建，已合并并切回 `*/main`。
- 结论：**NAFORI 可接入。当前出口加入 NAFORI Cloudflare allowlist 后，Readonly both 22/22 PASS、Full both 30/30 PASS（两次连续 Full 通过，0 unexpected/high-risk mutation）。唯一代码修复是 mobile checkout 变体文本拼接解析。CI/Jenkins 出口必须保持在 allowlist 中。**

## 1. 站点概况

| 项目 | 结果 |
| --- | --- |
| 平台 | Shopify |
| Shopify shop | `sz0efx-qg.myshopify.com` |
| 主题 | Mr Parker `11.2.0`（theme id `146701877366`） |
| 同主题参考 | Shirees 也是 Mr Parker（`11.1.1`），选择器可大量复用 |
| 前台域名 | `https://www.nafori.com`（`nafori.com` 301 到 www） |
| CDN / 边缘 | Cloudflare |
| 语言 / 币种 | `en` / `USD`（当前浏览器地理为 SG；checkout 路径出现 `en-sg`，需确认目标市场） |
| 目标 Collection | `/collections/mother-of-the-bride-dresses`（36 个商品卡，已验证） |
| Direct PDP | `/products/mermaid-velvet-evening-gown-party-floor-length-high-neck-long-sleeves-with-side-split-n456932` |
| 商品选项 | 颜色、常规尺码、Custom Size + 5 个定制测量字段 |
| Collection 筛选 / 排序 | 未观察到筛选；有 `select#SortBy[name="sort_by"]` |

主题与 Shirees 接近，现有 `pages/` 页面对象大部分可以直接复用；主要差异在搜索结果的 DOM 容器、移动菜单父级选择器的写法，以及访问/网络边界。

## 2. 访问与反爬（首要确认项）

### 2.1 现象（allowlist 前）

直接使用 `curl` 或默认 Playwright headless Chromium 访问首页会得到 Cloudflare 挑战页：

```text
HTTP/1.1 403 Forbidden
Cf-Mitigated: challenge
Server: cloudflare
title: Just a moment...
```

本地矩阵测试结果：

| 场景 | 结果 |
| --- | --- |
| `curl`（无浏览器指纹） | `403` Cloudflare challenge |
| 默认 headless Chromium（UA 含 `HeadlessChrome`） | `403` Cloudflare challenge |
| headless Chromium + 普通桌面 Chrome UA | `200`，`window.Shopify` 正常 |
| headless WebKit + iPhone 14 设备描述 | `200` |
| headed Chromium / headed WebKit | `200` |
| 现有 Mondressy / Lavetir / Shirees 的默认 headless Chromium | `200` |

结论：**这是 allowlist 前的现象。** NAFORI 的边缘 Bot 检测比现有三个站点更严格；当时默认 headless 桌面 Chromium 会停在挑战页。当前测试出口加入 allowlist 后，signed headless Chromium 已返回 `200`，不再需要站点级 UA override。移动端 WebKit 的 UA 不含 Headless 标记，之前也能通过。

### 2.2 凭证实测（2026-12-07，allowlist 前）

已从本地凭证文件加载 `NAFORI_US_SHOPIFY_*` 凭证：三件套完整，过期时间为 **2027-01-13T07:30:55Z**。当时没有解决页面访问，暴露出关键的边缘策略冲突：

| 请求 | 结果 |
| --- | --- |
| 普通桌面 Chrome UA + 不带签名头 | `200`，Shopify 正常 |
| 普通桌面 Chrome UA + 只带 `Signature` | `200`，Shopify 正常 |
| 普通桌面 Chrome UA + 只带 `Signature-Input` | `403` Cloudflare challenge |
| 普通桌面 Chrome UA + 只带 `Signature-Agent` | `403` Cloudflare challenge |
| 普通桌面 Chrome UA + 三件套 | `403` Cloudflare challenge |
| `/cart.js` 不带任何签名头 | `200` |
| `/cart.js` 带三件套 | `200` |

结论：

- 观测上，**`Signature-Input` / `Signature-Agent` 参与后会触发 NAFORI 的 Cloudflare 挑战**；`Signature` 单独存在不会。可能是 Cloudflare 对这两个头的规则，也可能是三件套签名对当前文档请求范围无效；需要 Cloudflare / Shopify 侧确认。
- `/cart.js` 本身不要求签名，带不带都返回 200，所以 `validate_site_access.py` 的 `/cart.js` 检查在 NAFORI 上是**假阳性**，不能证明页面访问可用。
- 用正式 `access.mode: signed_request` 跑 Readonly both：**0 PASS / 6 FAIL / 16 BLOCKED**，所有页面入口都在 Cloudflare 挑战页失败。
- 用 Web Bot Auth 公钥（keyid `SjjyXvQ2...`）验证本地 `Signature`：对 `@authority=www.nafori.com` + `Signature-Agent="https://shopify.com"` 的签名基是 **VALID**，对 apex `nafori.com` 无效。也就是说本地凭证确实是 **www 作用域**，不是 host 写错或签名损坏。
- 对照组：同一套“普通 UA + 各自站点 signed headers”在本地访问 Lavetir / Mondressy / Shirees 首页都是 `200`，只有 NAFORI 是 `403`。所以不是“本地环境完全不能用 signed headers”，而是 NAFORI 的边缘/授权策略对当前出口或当前签名有额外限制。
- 这说明当前“所有白名单请求都注入三件套”的 signed-request 传输方式与 NAFORI 的边缘规则不兼容；不是选择器或凭证过期问题。
- 可供 Cloudflare 日志排查的 Ray ID（2026-12-07）：unsigned `200` = `a65ff8bcacf1fdf8-SIN`；signed-all `403` = `a65ff8c9fc6086fb-SIN`。

### 2.3 可选方案

按推荐顺序：

1. **Cloudflare WAF / 出口 IP allowlist + signed request**：给 NAFORI 的 Cloudflare 规则放行 Jenkins/测试出口，或对 `Signature-Input` / `Signature-Agent` 做 WAF skip。这样能保留项目现有的完整 signed-request 契约，是最干净的方案。
2. **Unsigned 站点 + 普通 Chrome UA**：`access.mode: none`，并给 desktop context 设置普通 Chrome UA。实测页面可以 `200` 加载；代价是不再注入签名头，需要评估这是否符合该站点的授权/安全要求。移动端 WebKit 默认 UA 也可以加载。
3. **只注入 `Signature`（不注入另外两个头）**：页面可以加载，但这不符合现有 `validate_signature_headers()` 的三件套契约，也会让访问验证/审计失去意义，不建议作为正式方案。
4. **只用 headed / Xvfb**：当前 CI 没有这条路径，不建议为单个站点引入。

最终采用了方案 1：把测试出口加入 NAFORI Cloudflare allowlist，保留完整 signed-request 契约。allowlist 后 signed curl / signed Chromium 均 `200`，Readonly/Full 全绿（见 2.5）。仍应记住：`/cart.js` 200 不能单独作为页面访问通过的证据。

### 2.4 为什么 Jenkins Uptime Check 能通过

2026-12-07 查看了 Jenkins `Monitoring/Shopify/Uptime Check/nafori.com` 的 **#3914** 构建：

- 该任务使用 **curl**（不是 Playwright 浏览器），从 Jenkins 节点请求 7 个页面：`/`、`/collections/all`、`/collections/all-occasion-dresses`、一个 PDP、`/cart`、`/search?q=dress`、`/pages/track-my-order`。
- 请求带 `NAFORI_US_SHOPIFY_*` 三件套、普通 Chrome UA、`Referer: https://www.google.com`、`Accept-Language` 等。
- #3914 的 7 个页面全部返回 **200**，构建 **SUCCESS**。

另外，Jenkins 的 `Shirees - Website Smoke - Readonly` #336 显示：

```text
Proxy: direct mode
... 11/11 PASS (desktop) + 11/11 PASS (mobile) = 22/22
```

它同样使用 Playwright + signed headers，从 Jenkins 节点直连（无代理）就能跑通。这说明 **Jenkins 节点的出口本身被 NAFORI 的 Cloudflare 信任/加白**，不是代理配置，也不是 curl 专属放行。

但同一套 curl 参数在本地执行时：

- 带 signed headers：**403**
- 不带 signed headers：**200**

同一套 signed headers 在本地用 Chromium 打开首页：**403**；不带 headers + 普通 Chrome UA：**200**。Lavetir / Mondressy / Shirees 在本地带各自 signed headers 都是 **200**。

因此可以排除：

- 不是签名损坏或 host 写错（本地签名已用 Web Bot Auth 公钥验证为 `www.nafori.com` 有效）；
- 不是“本地完全不能用 signed headers”（其他站点可以）；
- 不是单纯的 curl vs browser（本地 curl 也 403）。

最合理的解释是：**NAFORI 的 Cloudflare 对“带 Web Bot Auth 签名头的请求”有来源 IP/ASN/WAF allowlist，Jenkins 出口被信任，本地 SG 出口不被信任。** Uptime Check 从 Jenkins 出口跑，所以 200；本地直连就被 challenge。它证明的是 Jenkins 出口 + signed curl 可用，不是浏览器 UI smoke 可用。

仍需对比的变量：

| 变量 | 需要对比的内容 |
| --- | --- |
| 出口 IP / 代理 | Jenkins 是 `Proxy: direct mode` 且 signed 页面 22/22；本地 SG 出口 signed 403。说明 Jenkins 节点出口被信任，本地/测试出口没有。 |
| NAFORI WAF allowlist | 已完成：当前本地/测试出口已加入 NAFORI 的 Cloudflare allowlist。CI/Jenkins 出口也要保持。 |
| 凭证是否真的同一份 | Jenkins access 步骤打印的 `Expires:` 是否也是 `2027-01-13T07:30:55Z`；`Signature-Input` 的 `created` 是否也是 `2026-10-15T07:30:55Z`。只看变量名相同不够。 |
| Jenkins 实际跑了什么 | Uptime Check 会带 signed headers 用 curl 检查 7 个页面，但不跑 Playwright 页面选择器；`access` 只检查 `/cart.js`，在 NAFORI 上会假阳性。只有 `site=nafori` 的 Readonly/Full 全绿才算 UI smoke 通过。 |
| 代码/配置版本 | Jenkins 构建的 commit SHA、`configs/sites/nafori.yaml` 的 `access.mode`、是否用了站点级 UA/proxy 覆盖。 |
| 浏览器环境 | Jenkins 的 Chromium/Playwright 版本、是否 headed/Xvfb、Linux vs Windows 的 TLS/HTTP2 指纹。 |

如果 Jenkins 的 `access` 步骤显示 PASS、但 Readonly 22/22 没有通过，那么结论就是“Jenkins 也只过了假阳性 gate，页面同样被 Cloudflare 挡住”。如果 Jenkins 的 Readonly 22/22 确实通过，优先对比 Jenkins 的代理/出口和凭证 `Expires`/`created`。

### 2.5 最终结果（2026-12-07，allowlist 后）

当前测试出口加入 NAFORI Cloudflare allowlist 后：

| 检查 | 结果 |
| --- | --- |
| 本地 signed curl 首页 | `200` |
| 本地 signed Chromium 首页 | `200` |
| Readonly both | **22/22 PASS，0 mutation violation** |
| Full both（第一次，修复 mobile 变体解析后） | **30/30 PASS** |
| Full both（第二次复跑） | **30/30 PASS** |
| Full mutation audit | `EXPECTED=18`、`UNEXPECTED=0`、`HIGH_RISK=0`、`BLOCKED=0` |

一条代码修复：NAFORI 的 mobile checkout 会把相邻文本节点拼成 `BlackSize: US00Discount code...`，没有空格。`checkout_variant_matches()` 现在只在固定的 `Size:` / `Discount code` 标签前补边界，并在颜色不匹配时 fail closed；`tests/test_checkout_variant_matching.py` 已补用例，19 个用例通过。Desktop checkout 不再需要特殊处理。

结论：**访问层已解决；Readonly/Full 本地均全绿。** CI/Jenkins 出口必须继续保持在 NAFORI Cloudflare allowlist 中，否则会重新回到 403。

### 2.6 Jenkins 首跑（feature branch）

在 `feat/nafori-ci-onboarding` 上创建并运行了两个固定任务：

| 任务 | 结果 |
| --- | --- |
| `Nafori - Website Smoke - Readonly` #2 | **SUCCESS，22/22**；CI publication ACKNOWLEDGED |
| `Nafori - Website Smoke - Full` #2 | **SUCCESS，30/30**；12 个文件扫描，CI publication ACKNOWLEDGED |
| `Framework - Offline Regression` PR #36 | pytest 1389 passed / 2 skipped；其余 gate 继续运行 |

Readonly/Full 的 Jenkins 控制台都显示 `Site: nafori`、`Credentials: loaded`、`Expires: 2027-01-13T07:30:55+00:00`，并完成 signed access 检查。合并后需把两个 job 的 Branch Specifier 从 feature branch 切回 `*/main`。

## 3. 页面与选择器

以下选择器均在 Chromium 1440×900 和 WebKit iPhone 14 上实际验证；表格中的“数量”是当前页面实测值，不是硬编码期望。

### 3.1 Home

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| header | `header.header__wrapper` | 两端可见 |
| logo | `#logo a[href="/"]:visible` | 桌面/移动各有一个 logo，`:visible` 取当前端 |
| search（desktop） | `a[aria-label="Search our store"]:visible` | 打开 `#slideout-search` |
| search（mobile） | `button[aria-label="Open navigation"]` | 移动端搜索在导航抽屉内 |
| cart | `button[aria-label="Open cart"]:visible` | 两端可用 |
| desktop menu | `header ul.gm-menu-trigger-hover` | 桌面 7 个一级项 |
| mobile trigger | `button[aria-label="Open navigation"]` | 移动端抽屉入口 |

### 3.2 Search

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| container（desktop） | `#slideout-search` | 打开后可见 |
| open_state（desktop） | `#slideout-search:popover-open` | 已验证 |
| input（desktop） | `#search-slideout-input` | `name=q` |
| close（desktop） | `#slideout-search button[aria-label="Close search"]` | 已验证 |
| container（mobile） | `#slideout-mobile-navigation` | 移动搜索在导航抽屉 |
| open_state（mobile） | `#slideout-mobile-navigation:popover-open` | 已验证 |
| input（mobile） | `#search-mobile-navigation` | `name=q` |
| close（mobile） | `#slideout-mobile-navigation button[aria-label="Close navigation"]` | 已验证 |
| predictive 容器 | `#predictive-search-slideout, #predictive-search` | 桌面/移动各一 |
| predictive 商品链接 | `#predictive-search-slideout a[href*="/products/"], #predictive-search a[href*="/products/"]` | 实测 6 条 |
| results_grid | `#searchResultsWrapper` | 与 Shirees 的 `#skusearchgrid` 不同 |
| result_card | `#searchResultsWrapper .product-index` | `dress` 实测 24 张卡 |
| result_link | `#searchResultsWrapper a.titlelink` | 实测 22 个 title link，足够打开首个 PDP |
| no_results | `#searchResultsWrapper` | 没有专用空态 class；文案见下 |
| no_results_text | `No results.` | 空结果页文案为 `No results. Use fewer filters or clear all` |

搜索结果页 URL 是 `/search?q=...&options%5Bprefix%5D=last`，`SearchPage.current_query()` 能正确读取 `q`。

### 3.3 Navigation

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| smoke_collection | `Mother Dresses` / `/collections/mother-of-the-bride-dresses` | 36 个商品卡 |
| desktop menu | `header ul.gm-menu-trigger-hover` | 1440 宽下为 hover 模式 |
| desktop item | `header ul.gm-menu-trigger-hover > li.gm-item` | 7 个一级项 |
| desktop parent | `header ul.gm-menu-trigger-hover > li.gm-item > a[title="Wedding"]` | hover 后展开 |
| desktop target | `a[title="Mother Dresses"][href="/collections/mother-of-the-bride-dresses"]` | 在 `primary_menu()` 内相对定位 |
| mobile trigger | `button[aria-label="Open navigation"]` | 已验证 |
| mobile drawer | `#slideout-mobile-navigation` | 已验证 |
| mobile drawer_open | `#slideout-mobile-navigation:popover-open` | 已验证 |
| mobile menu | `#slideout-mobile-navigation .gm-menu-mobile` | 7 个一级项 |
| mobile close | `#slideout-mobile-navigation button[aria-label="Close navigation"]` | 已验证 |
| **mobile parent** | **`a[title="Wedding"]`** | **必须相对 mobile menu，不能写全文档路径** |
| mobile target | `a[title="Mother Dresses"][href="/collections/mother-of-the-bride-dresses"]` | 展开后可见 |

重要实现细节：`NavigationPage._mobile_parent_locator()` 会在 `primary_menu()`（即 `#slideout-mobile-navigation .gm-menu-mobile`）下面再执行一次 locator。如果把 `mobile_target_parent` 写成 `#slideout-mobile-navigation .gm-menu-mobile a[title="Wedding"]`，会变成嵌套的绝对选择器，`parent_count=0`，移动导航会失败。使用相对选择器 `a[title="Wedding"]` 已验证可通过。

主题在窄视口下会把桌面菜单 class 从 `gm-menu-trigger-hover` 切成 `gm-menu-trigger-click_toggle`；当前契约固定桌面 1440 宽，使用 hover class 是正确的。如果未来要支持更窄的桌面视口，需要同时验证 `desktop_target_parent` 的 hover/click 行为。

移动端点击 collection 后 URL 可能带 `_su_rec=...` 跟踪参数；现有 `_c_nav01` 只比较 `urlparse(url).path`，所以不受影响。不要在未来版本给导航断言增加严格 query 比较。

### 3.4 Collection

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| product_grid | `#CollectionProductGrid` | 已验证 |
| product_card | `#CollectionProductGrid .product-index` | 36 张 |
| product_link | `a.titlelink` | 每个卡片的主标题链接 |
| product_title | `a.titlelink` | 文本即可 |
| sort | `select#SortBy[name="sort_by"]` | 已验证 |
| filters | 无 | `capabilities.collection.filters: false` |

`CollectionPage.open_suitable_product()` 在该 collection 上实测可选择第 1 张卡并打开 PDP；`has_visible_color_control()` 对首个商品返回 true。

### 3.5 Product

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| purchase_area | `form.product_form.js-prod-form-submit` | ATC 表单；`id` 是动态 `product-form-buttons-template--...` |
| title | `h1.product-title` | 已验证 |
| price | `#product-price .price-item--sale[data-sale-price], #product-price .price-item--regular` | 兼容促销/非促销商品；实测 `$142.99` |
| gallery | `.js-product-gallery` | 已验证 |
| color group | `.product__variants-swatches .swatches__container` | 24 个颜色 radio（隐藏）+ label |
| add_to_cart | `#addToCart` | `input[type=submit]` |
| size group | `.shopify-size-selector[data-size-type="general_size"]` | 18 个选项（Custom + 17 个常规） |
| size option | `input[type="radio"][name="properties[Size]"]` | 隐藏 radio，点击关联 label |
| custom size | `Custom Size` | 选择后出现 `#custom-size-form` |
| custom fields | `#custom-size-form input[type="number"]` | Bust / Waist / Hips / Hollow to Floor / Height |

`color_option_control.strategy: associated_label` 已验证：颜色 radio 隐藏，label 可见；`select_color()` 实测选择 `Dark Green` 并更新选中态。
`size_resolver` 的关键点：size radio 的 `form` 属性指向 ATC 表单的动态 `id`，所以 `purchase_area` 必须用 `form.product_form.js-prod-form-submit`，`SizeOptionResolver.detect()` 的关联检查才能通过。实测 `select_size()` 选择 `US00`，ATC 可用。
Custom Size 选中后，`#custom-size-form` 内 5 个测量字段可见；其中 Bust / Waist / Hips / Hollow to Floor 带 `required`，Height 不带。

### 3.6 Cart

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| drawer | `#slideout-ajax-cart` | `popover="manual"` |
| drawer_open | `#slideout-ajax-cart:popover-open` | AJAX 重渲染后实测为 true；`.slideout--active` 也可观察 |
| cart_item | `.ajax-cart__cart-item:visible` | 已验证 |
| item_title | `.ajax-cart__title > a` | 已验证 |
| variant_properties | `.ajax-cart__cart-variants` | 包含 `Color:` / `Size:` |
| remove | `li.ajax-cart__item-remove.js-cart-remove` | 已验证 |
| quantity_input | `.ajax-cart__qty-input` | 已验证 |
| quantity_plus | `.ajax-cart__qty-control--up` | 已验证 |
| quantity_minus | `.ajax-cart__qty-control--down` | 已验证 |
| subtotal | `#slideout-ajax-cart .ajax-cart__final-details .subtotal` | 已验证 |
| checkout_button | `#checkout` | 标准 `input[name=checkout]` |

实测加购后抽屉、商品行、颜色/尺码、移除、`1 -> 2 -> 1` 数量变更均可用，`/cart/change` 响应正常。数量变化后 subtotal 和头部购物车计数大约有 2 秒的异步延迟；Full 的 subtotal 只做观察，数量断言会等待 `/cart/change` 响应和 input 值，风险可控。
未观察到 gift/promotion 弹窗，`promotion_gift_dismiss` 暂不需要。

### 3.7 Checkout

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| root | `#checkout-main` | 已验证 |
| contact | `#contact` | `h2` |
| delivery | `#deliveryAddress` | `h2` |
| shipping_form | `#shippingAddressForm` | 已验证 |
| email | `#email` | 只做存在性检查 |
| express | `#express-checkout-heading` | 只做观察 |

实测 desktop / mobile 都能从购物车进入 Shopify Checkout；`CheckoutPage.core_sections_present()` 四项全 true；mobile 的 `Order summary` 默认折叠，`ensure_order_summary_visible()` 可展开；订单摘要包含商品名、`Dark Green`、`Size: US00`、数量 1、`$128.70`。未填写地址、未点击支付。

## 4. 能力评估

| 能力 | 结论 | 依据 |
| --- | --- | --- |
| Readonly Direct | 可支持 | Direct PDP + 变体选择 + ATC 可用 |
| Readonly Search | 可支持 | 搜索打开、提交、结果卡、打开 PDP、变体选择均通过 |
| Readonly Browse | 可支持 | Home / 导航 / Collection / 合适商品 / PDP 均通过 |
| Full Cart | 已通过 | ATC、购物车一致性、1→2→1、checkout 入口均通过 |
| Full Checkout | 已通过 | 核心区块、订单摘要、数量/颜色/尺码可读；30/30 Full 通过 |
| Custom Size | 支持，但业务用例未自动选择 | 选项和测量字段存在；`SizeOptionResolver` 明确禁止自动选择 custom size |
| Collection filters | 不支持 | 页面无筛选控件 |
| Collection sort | 支持 | `#SortBy` 存在 |

## 5. 本地试跑结果（重要，非生产结论）

### 5.1 signed_request 正式配置实跑（2026-12-07，allowlist 前）

用真实 `NAFORI_US_SHOPIFY_*` 凭证和 `access.mode: signed_request` 跑 Readonly both：

| 视口 | 结果 |
| --- | --- |
| Desktop（Chromium / 1440×900） | **0 PASS / 3 FAIL / 8 BLOCKED** |
| Mobile（WebKit / iPhone 14） | **0 PASS / 3 FAIL / 8 BLOCKED** |

所有页面入口都在 Cloudflare 挑战页失败；`/cart.js` 访问验证的 200 只说明 API 端点不校验签名，不能代表页面可用。根因见 2.2/2.3：`Signature-Input` / `Signature-Agent` 会触发 NAFORI 的 Cloudflare 挑战。**allowlist 后已恢复，最终结果见 2.5。**

### 5.2 unsigned harness 试跑

再用真实的 `WebsiteSmokeReadonlyV1Runner` + `ReadonlyMutationGuard`，以 `access.mode: none` 做本地 harness 试跑：

| 视口 | 结果 |
| --- | --- |
| Mobile（WebKit / iPhone 14） | **11/11 PASS，0 mutation violation** |
| Desktop（Chromium / 1440×900） | **5 PASS / 2 FAIL / 4 BLOCKED** |

Desktop 的失败点不是选择器：

- `RSMOKE-SEARCH-03`：目标 PDP 实际已经打开（失败截图可见商品页），但 `run_navigation` 在等待主框架 `request` 事件时超时。
- `RSMOKE-NAV-01`：目标 collection 实际已经打开（失败截图可见列表页），同样在等待主框架 `request` 事件时超时。
- 失败截图中页面内容正常，不是 Cloudflare 挑战页。
- 另外，unsigned 模式下边界把 Globo 菜单统计 POST（`a.globo.io/menu/track-impression`、`/m`）记为 gating 的 `REQUEST_TRANSPORT_FAILED`。

解释：

1. NAFORI 首页响应带 Shopify 的 `speculation-rules` 头，Chromium 会对 product/collection 链接做 **prefetch**。点击时页面可能直接使用预取结果，Playwright 侧不再出现一条新的主框架 `request`；而当前 `RequestBoundary.navigate()` 的核心逻辑是“点击后等一个主框架 request”，所以会超时。
2. `access.mode: none` 时，边界没有 attach 一个 `policy` 对象；`RequestBoundary` 的第三方 fetch/xhr POST 非 gating 规则依赖 `policy is not None`，因此 Globo 的统计 POST 失败被当成 gating。正式 `signed_request` 路径会 attach policy，按现有代码这类第三方 fetch/xhr POST 应是非 gating。
3. 用同样方式对 Shirees 做 ad-hoc unsigned 点击，也能复现 search result 的“页面已打开但等不到 request”超时；这说明它更像是 **unsigned + Shopify prefetch 的边界兼容性问题**，不是 NAFORI 的选择器问题。Shirees 生产 CI 使用真实 signed-request 凭证，所以不能直接用这次 unsigned 结果推断生产行为；但 NAFORI 的 signed 路径又被 Cloudflare 403 挡住，需要先解决访问层。

因此：

- **Mobile unsigned 结果可以作为较强证据**：选择器、导航、搜索、PDP、变体、ATC 检查都通过。
- **Desktop 的 prefetch 超时是 unsigned harness 的历史现象**：signed allowlist 生效后，desktop Readonly 11/11、Full 15/15 均通过，未再复现。推测 signed `route.fetch` 路径改变了预取/导航时序，但仍建议在 CI 观察。
- **最终状态**：Readonly 22/22、Full 30/30（两次连续 Full 通过），不再是阻塞项。

## 6. 风险与待确认

| 项 | 需要确认 / 风险 |
| --- | --- |
| Cloudflare 出口 allowlist | 本地出口已加白；CI/Jenkins 出口必须保持 allowlist。移除后 signed curl/browser 会回到 403。 |
| 目标市场 / 凭据前缀 | 当前 checkout 出现 `en-sg`，币种 USD；现有约定前缀 `NAFORI_US_SHOPIFY_` 是否仍适用？ |
| 桌面 prefetch 历史现象 | unsigned harness 曾出现 `run_navigation` 等不到 request；signed allowlist 后未复现。CI 稳定性观察时继续留意。 |
| 第三方流量 | Globo、Judge.me、Swishlist、Customizery、Facebook、Pinterest、Google、shop.app、pay.google.com 等；signed policy 下第三方 fetch/xhr POST 非 gating。首轮 CI 可开 `--traffic-inventory`。 |
| 移动 checkout 文本拼接 | 已修复：`BlackSize: US00Discount code...` 由 `checkout_variant_matches()` 处理；单测覆盖。 |
| 跟踪参数 | 移动导航 URL 可能带 `_su_rec=...`；按 path 比较即可，不要加严格 query 断言。 |
| 异步 subtotal | 数量变化后 subtotal/购物车计数约 2s 延迟；只做观察，不作为断言依据。 |
| 弹窗 | 多会话未观察到 cookie/营销弹窗；如果后续出现，再加 `blocking_overlay_dismiss`，不要预先猜选择器。 |
| 主题漂移 | NAFORI 是 Mr Parker 11.2.0，Shirees 是 11.1.1；升级后需要复跑选择器验证。 |

## 7. 建议接入顺序

当前本地已验证 Readonly/Full 全绿，后续按 CI 接入推进：

1. **保持出口 allowlist**：本地测试出口已加白；Jenkins/CI 固定出口必须保持在同一 allowlist 中，否则 signed 请求会回到 403。
2. **CI 站点配置（已完成，PR #36）**：
   - `scripts/run_smoke_ci.py` 的 `SITES` 已增加 `nafori`；
   - 已增加 `Jenkinsfile.full.nafori` / `Jenkinsfile.readonly.nafori`；
   - Jenkins credentials 绑定 `NAFORI_US_SHOPIFY_SIGNATURE`、`NAFORI_US_SHOPIFY_SIGNATURE_INPUT`、`NAFORI_US_SHOPIFY_SIGNATURE_AGENT`；
   - 已更新 `test_nafori_config.py`、`test_jenkins_pipeline_split.py`、`test_ci_run_context.py` 等站点参数化；
   - 已更新 README 的站点/凭据/Jenkins 表。
3. **Jenkins 首跑**：已创建 `Nafori - Website Smoke - Readonly` / `Nafori - Website Smoke - Full`，先在 feature branch `feat/nafori-ci-onboarding` 验证；合并后已切回 `*/main` 并保留 schedule。Full 首轮带 `--traffic-inventory`。
4. **稳定性基线**：至少保留一次完整 Readonly/both 和两次连续 Full/both 作为候选基线；正式稳定性历史仍按项目现有规则记录。

## 8. 结论

NAFORI 与现有 Shirees 同主题，页面对象和测试契约可以配置化复用。2026-12-07 在本地出口加入 NAFORI Cloudflare allowlist 后：

- Readonly both：**22/22 PASS**，0 mutation violation；
- Full both：**30/30 PASS**，连续两次通过；mutation `EXPECTED=18`、`UNEXPECTED=0`、`HIGH_RISK=0`；
- mobile checkout 的 `BlackSize: US00Discount code...` 拼接文本已由 `checkout_variant_matches()` 兼容，单测 19/19 通过。

当前没有阻塞性的选择器/业务问题；唯一需要持续保证的是 **Cloudflare egress allowlist**。下一步是 CI/Jenkins 接入和稳定性观察。

## 附录：站点配置

已验证的站点配置见 [configs/sites/nafori.yaml](../configs/sites/nafori.yaml)。本地 egress 已在 NAFORI Cloudflare 加白；CI/Jenkins 出口也必须保持在 allowlist 中，否则 signed 请求会重新得到 403。
