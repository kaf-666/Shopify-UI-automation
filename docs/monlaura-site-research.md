# MONLAURA 站点接入调研

- 调研日期：2026-12-10
- 目标站点：<https://www.monlaura.com/>
- 调研范围：只读 DOM / 页面能力 / 访问策略 / 本地试跑 / 配置与兼容性修复
- 结论：**MONLAURA 可接入。最终配置下 Readonly both 22/22 PASS，Full both 连续两次 38/38 PASS；0 unexpected / high-risk mutation。已发现并修复三个主题兼容点：`/cart/update.js` 购物车变更响应、原生 Size picker 位于 ATC 表单之外、Mobile 选色后的瞬时重渲染；另按同类遥测规则抑制 Jenkins 出口触发的 Facebook `/tr/` beacon 302。Full 覆盖 2 种商品模型。**

## 1. 站点概况

| 项目 | 结果 |
| --- | --- |
| 平台 | Shopify |
| Shopify shop | `xtds1w-yn.myshopify.com` |
| 主题 | Symmetry `8.1.0`（theme id `167408992316`，`theme_store_id 568`） |
| 前台域名 | `https://www.monlaura.com` |
| CDN / 边缘 | Cloudflare |
| 语言 / 币种 / 国家 | `en` / `USD` / `US` |
| 首页 body class | `mnl-index template-index ... theme_store_id_568` |
| 目标 Collection（导航） | `Wedding Party` -> `/collections/wedding-guest-dresses`（160 个商品） |
| Readonly Direct PDP | `/products/a-line-princess-mother-of-the-bride-dresses-floral-dresses-v-neck-jacquard-floor-length-formal-runched-wedding-guest-dresses-mra363612` |
| Full P1 | `/products/a-line-princess-mother-of-the-bride-dresses-floral-dresses-v-neck-short-sleeves-floor-length-elegant-satin-formal-dresses-floral-printed-dresses-with-front-split-belt-pocket-back-zipper-pleated-mra366606`（促销价，`color_variant_size_plugin`） |
| Full P3 | `/products/trumpet-mermaid-prom-dresses-satin-sweetheart-sleeveless-floor-length-dresses-with-corset-rhinestone-front-split-back-zipper-mraczhy-8888`（原生 Color+Size，`color_size_variant`） |
| 商品选项 | P1：Color variant + `properties[Size]` 属性尺码（含 Custom Size）；P3：原生 Color + 原生 Size variant。目录中另发现 71 个原生 Color+Size 商品 |
| Collection 筛选 / 排序 | `filter-container` 存在（Price / Color）；未发现原生 `select` Sort 控件 |

Symmetry 8.1.0 是 Clean Canvas 主题。页面对象大部分可以通过配置复用；差异主要集中在购物车抽屉的移除/数量接口、单色商品的变体展示、原生 Size picker 的 DOM 位置，以及搜索 predictive 建议。Full 的 P1/P3 分别覆盖 `color_variant_size_plugin` 与 `color_size_variant` 两种模型。

## 2. 访问与反爬

### 2.1 现象

- 未签名 `curl` 访问首页返回 Cloudflare 挑战页：

```text
HTTP/1.1 403 Forbidden
Cf-Mitigated: challenge
Server: cloudflare
title: Just a moment...
```

- 使用 `MONLAURA_US_SHOPIFY_*` signed request 的 Playwright Chromium / WebKit 访问首页返回 `200`，`window.Shopify`、主题和商品数据均正常。
- signed `/cart.js` 返回 `200`；访问验证脚本的 signed 请求通过。
- 本次本地出口不需要像 NAFORI 那样额外加入 Cloudflare allowlist；但页面访问依赖 signed request 与当前出口，CI/Jenkins 出口需要单独确认。

### 2.2 凭证

本地凭证文件：`C:\Users\33797\.shopify-monitor\monlaura-secrets.ps1`

| 项目 | 值 |
| --- | --- |
| 环境变量前缀 | `MONLAURA_US_SHOPIFY_` |
| 三件套 | `SIGNATURE` / `SIGNATURE_INPUT` / `SIGNATURE_AGENT` |
| 当前 `expires` | **2027-02-01T07:17:40Z** |
| `allowed_hosts` | `monlaura.com`, `www.monlaura.com` |

`python scripts/validate_site_access.py --site monlaura --viewport both` 结果：PASS（双端 `/cart.js` 200、凭证完整、未过期、Host 隔离通过、不打印凭证）。

## 3. 页面与选择器

以下选择器均在 Chromium 1440×900 与 WebKit iPhone 14 上实际验证；数量是本次页面实测值。

### 3.1 Home

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| header | `#pageheader` | 实际站点头部；DOM 中第一个 `<header>` 是隐藏的购物车抽屉头部，不能直接用 `header` |
| logo | `a.logo__link` | 两端可见 |
| search | `a.show-search-link:visible` | 两端同一个入口 |
| cart | `a.cart-link:visible` | 两端同一个入口 |

### 3.2 Search

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| trigger | `a.show-search-link` | 打开覆盖式搜索 |
| open_state | `body.show-search` | 打开后 body 增加该类 |
| container | `.main-search__container` | 打开后可见 |
| input | `input.main-search__input` | `name=q`，placeholder `Search our store` |
| submit | `button.main-search__button` | `aria-label=Search`，`type=submit` |
| close | `button.main-search__close` | `aria-label=Close` |
| results_grid | `#product-grid` | 正向结果与空结果共用 |
| result_card | `#product-grid > product-block` | 主题的 `<product-block>` 自定义元素 |
| result_link | `#product-grid a.product-link:not([aria-hidden="true"])` | 每张卡有图片链接（aria-hidden）和标题链接；取标题链接 |
| no_results | `main#content` | 零结果页文案为 `No results found for "..."` |
| no_results_text | `No results found` | `SearchPage` 用它判定空态 |

实测：

- `q=dress` 搜索结果 **28 张卡**（`result_link` 28 条）。
- 空查询 `qa-no-result-...`：`#product-grid` 为 0 张卡，`main#content` 包含 `No results found for ...`。
- `<search-suggestions>` 自定义元素存在，但本次探测没有看到可读的 predictive 商品建议（`predictive_products=0`）；因此配置中**没有**依赖 predictive 选择器，搜索提交仍通过 Enter 正常进入 `/search?q=dress`。

### 3.3 Navigation

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| smoke_collection | `Wedding Party` -> `/collections/wedding-guest-dresses` | 第一张卡为多色商品 |
| desktop_menu | `ul.gm-menu.gm-menu-trigger-hover` | Globo 桌面菜单，8 个一级项 |
| desktop_menu_item | `ul.gm-menu.gm-menu-trigger-hover > li.gm-item` | 8 个 |
| desktop_target_parent | `ul.gm-menu.gm-menu-trigger-hover > li.gm-item > a.gm-target[href="/collections/wedding"]` | `Wedding Party` 顶级入口；hover 展开 |
| mobile_trigger | `button.mobile-nav-toggle[aria-label="Menu"]` | 移动端汉堡 |
| mobile_drawer | `.mobile-navigation-drawer` | 移动导航抽屉容器 |
| mobile_drawer_open | `body.reveal-mobile-nav` | 打开后 body class |
| mobile_menu | `.mobile-navigation-drawer ul.gm-menu-mobile` | 抽屉内 Globo 菜单 |
| mobile_menu_item | `.mobile-navigation-drawer ul.gm-menu-mobile > li.gm-item` | 一级项 |
| mobile_close | `.mobile-navigation-drawer a.mobile-nav-toggle[aria-label="Close"]` | 打开后可见 |
| mobile_target_parent | `a.gm-target[href="/collections/wedding"][role="button"]` | 相对 `mobile_menu`；打开后变为 `role=button`，点击展开 |
| target_collection | `a.gm-target[href="/collections/wedding-guest-dresses"]` | 相对当前 primary menu；与父级 href 不同 |

实测：

- 桌面 `Wedding Party` hover 后，`Wedding Guest Dresses` 由隐藏变为可见；真实点击进入目标 collection。
- 移动端打开抽屉后，点击 `Wedding Party`（`role=button`）展开，`Wedding Guest Dresses` 可见；真实点击进入。
- 桌面菜单是 Globo 的 `gm-menu-trigger-hover`；窄视口会切换成 click-toggle 版本，当前契约固定 1440 桌面宽，使用 hover class 正确。
- 目标链接带 `target="_blank"`；`NavigationPage.open_collection()` 已支持新标签页/同页解析。

### 3.4 Collection

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| product_grid | `#product-grid` | 已验证 |
| product_card | `#product-grid > product-block` | 40 张/页 |
| product_link | `a.product-link:not([aria-hidden="true"])` | 卡片标题链接；图片链接 aria-hidden |
| product_title | `.product-block__title` | 卡片标题 |
| filters | `filter-container` | 页面存在 Price / Color 筛选面板；当前 smoke 未执行筛选 |
| sort | 未配置 | 未找到原生 `select` Sort 控件；`capabilities.collection.sort: false` |

说明：Collection 卡片链接形如 `/collections/<handle>/products/<handle>`；`CollectionPage` 会规范化为 `/products/...`，可直接打开 PDP。

### 3.5 Product

| 名称 | 选择器 / 配置 | 说明 |
| --- | --- | --- |
| purchase_area | `form.js-product-form` | ATC 表单 class 稳定；`id` 是动态 `product-form-template--...__main` |
| title | `h1.product-title` | 含商品编号 + 标题 |
| price | `.product-info__price .price__current:visible` | 促销商品为 `Sale price $...`，非促销为 `Regular price $...` |
| gallery | `media-gallery.media-gallery` | 已验证 |
| color group | `.option-selector[data-option-name="color"]` | 隐藏 radio + 可见 `label.opt-label--swatch` |
| color control | `strategy: associated_label` | 点击关联 label，`radio.checked` 验证 |
| add_to_cart | `form.js-product-form button[name="add"]` | 普通 Add to cart，排除 Buy it now |
| size group（属性模型） | `.shopify-size-selector[data-size-type="general_size"]` | 18 个选项（含 Custom Size） |
| size option（属性模型） | `input[type="radio"][name="properties[Size]"]` | 隐藏 radio，外层可见 `label.style-select-item` |
| size model（属性模型） | `SIZE_MODEL_04` / associated_label | `wait_option_selector` 排除 Custom Size |
| native size group | `fieldset.option-selector[data-option-name="size"]` | P3 原生 Size 变体，9 个选项（US0–US16W） |
| native size option | `input[type="radio"]` | 隐藏 radio，外层可见 `label.opt-label--btn` |
| native size model | `MONLAURA_NATIVE_COLOR_SIZE` / associated_label | `purchase_scope_selector: product-form.js-product` |
| custom size | `#custom-size-form` | 仅属性尺码模型；选择 Custom Size 后出现 |
| custom fields | `#custom-size-form input[type="number"]` | Bust / Waist / Hips / Hollow to Floor / Height |

关键实现点：

- 属性尺码 radio 的 `form` 属性指向动态 ATC 表单 id；`purchase_area` 使用 `form.js-product-form`，`SizeOptionResolver.detect()` 的关联检查能通过。
- 原生 Size picker 位于 `variant-picker` 内，和 ATC form 是 `product-form.js-product` 下的兄弟节点，不在 form 内；通过 `purchase_scope_selector` 要求 group 与 purchase area 的 `closest()` 是同一个 product-form。
- 颜色/尺码 radio 是隐藏的，但都包在可见 `<label>` 内；`associated_label` 策略实测可选择并验证 `checked` 状态。
- Custom Size 是属性尺码，不进入 Shopify variants；`SizeOptionResolver` 明确禁止自动选择 custom size，只验证普通尺码。
- Full P1：促销价 `$179.99`（compare-at `$209.99`），6 个颜色，属性 Size；Full P3：常规价 `$139.99`，8 个颜色，9 个原生 Size。Readonly 仍使用 MRA363612（常规价 `$169.99`，属性 Size）。

### 3.6 Cart

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| drawer | `cart-drawer.js-cart-drawer` | 原生自定义元素 |
| drawer_open | `cart-drawer[open]` | 打开后设置 `open` 属性；`aria-hidden=false`，transform 归零 |
| cart_item | `.cart-item` | 抽屉商品行 |
| item_title | `.cart-item__title a` | 已验证 |
| variant_properties | `.cart-item__variant, .line-item-property` | Color 在 `.cart-item__variant`，Size 在 `.line-item-property` |
| quantity_input | `input.cart-item__quantity-input` | `name=updates[]` |
| quantity_plus | `a.quantity-up` | 主题数量 + |
| quantity_minus | `a.quantity-down` | 主题数量 -；qty=1 时点击置 0 并移除行 |
| remove | `a.quantity-down` | **主题在抽屉内把 `.cart-item__remove` 设为 `display:none`**；可见的移除路径是 qty=1 时的减号 |
| subtotal | `.cart-drawer__footer .subtotal .theme-money` | 实测 `$131.40 USD` / `$262.80 USD` |
| checkout_button | `a[href="/checkout"]` | 抽屉内标准 Checkout 链接，非 `button[name=checkout]` |

实测：

- ATC 后抽屉打开，商品行包含标题、Color/Size（多色商品）、价格、数量、移除/减号、Subtotal、Checkout。
- 数量 `1 -> 2 -> 1` 正常，Subtotal 同步 `$131.40 -> $262.80 -> $131.40`。
- 主题使用 **`POST /cart/update.js`**（不是 `/cart/change.js`）处理数量与移除。
- 自动应用 `First Order 10% Off`（自动折扣），因此 PDP 单价与购物车/Checkout 的 final price 不同；现有 Full 价格断言能处理 discounted unit/final。

### 3.7 Checkout

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| root | `main#checkout-main` | 已验证 |
| contact | `#contact` | 已验证 |
| delivery | `#deliveryAddress` | 已验证 |
| email | `#email` | 只做存在性检查 |
| shipping_form | `#shippingAddressForm` | 已验证，不填写 |
| express | 未配置 | 观察到的 checkout 没有 `#express-checkout-heading` |

实测：从抽屉点击 `a[href="/checkout"]` 进入 `https://www.monlaura.com/checkouts/cn/<token>/en-us?...`；`checkout-main`、`contact`、`deliveryAddress`、`email`、`shippingAddressForm` 均存在；Order summary、商品、数量、Color/Size、价格和 Subtotal 均可读。未填写地址，未点击支付/快捷支付，未提交订单。

## 4. 能力评估

| 能力 | 结论 | 依据 |
| --- | --- | --- |
| Readonly Direct | 可支持 | Direct PDP + Color/Size 选择 + ATC 可用 |
| Readonly Search | 可支持 | 搜索打开、提交、28 张结果卡、打开 PDP、变体选择均通过 |
| Readonly Browse | 可支持 | Home / 导航 / Collection / 合适商品 / PDP 均通过 |
| Full Cart | 已通过 | ATC、颜色/尺码/价格、1→2→1、Checkout 入口、移除均通过 |
| Full Checkout | 已通过 | 核心区块、Order summary、数量/颜色/尺码/价格一致 |
| Full 模型覆盖 | 2 种 | P1 `color_variant_size_plugin`（属性 Size）；P3 `color_size_variant`（原生 Color+Size）。`color_size_plugin` 未覆盖：plugin-color 仅出现在 Fabric Swatch，且这些商品没有 Size。 |
| Custom Size | 支持，但 smoke 不自动选择 | 属性模型的选项和 5 个测量字段存在；`SizeOptionResolver` 禁止自动选择 custom size |
| Collection filters | 页面存在 | `filter-container`（Price / Color）；当前 smoke 未执行 |
| Collection sort | 当前未配置 | 未发现原生 `select` Sort 控件 |
| Predictive search | 未依赖 | `<search-suggestions>` 存在但本次未读到可读建议；`predictive_products=0` |

## 5. 本地试跑结果

### 5.1 Readonly

| 视口 | 结果 | 说明 |
| --- | --- | --- |
| Desktop（Chromium / 1440×900） | **11/11 PASS** | 0 mutation violation |
| Mobile（WebKit / iPhone 14） | **11/11 PASS** | 0 mutation violation |
| 合计 | **22/22 PASS** | 最终配置 |

结果文件：`artifacts/website-smoke-readonly-v1/monlaura/20261210_114341_c4b0454c7ee9/results.json`

### 5.2 Full（最终配置连续两次）

| 运行 | Desktop | Mobile | 合计 | Mutation |
| --- | --- | --- | --- | --- |
| #1 `20261210_133956_123471256b42` | 19/19 PASS | 19/19 PASS | **38/38 PASS** | EXPECTED=28，UNEXPECTED=0，HIGH_RISK=0，BLOCKED=0 |
| #2 `20261210_134750_8d27d9f9ed45` | 19/19 PASS | 19/19 PASS | **38/38 PASS** | EXPECTED=28，UNEXPECTED=0，HIGH_RISK=0，BLOCKED=0 |

两次 Full 均为 `TRANSACTIONAL_SAFE`，Pre-clean PASS、Cleanup PASS，Checkout 正常进入并完成核心校验。P3 在两端均实测选择原生 Color `Red` + 原生 Size `US2`，ATC、购物车与价格校验通过。

### 5.3 过程中发现的兼容点

#### 5.3.1 `/cart/update.js`

Symmetry 的抽屉数量和移除使用的是 `POST /cart/update.js`，而现有框架的数量变化等待与多商品移除断言只接受 `POST /cart/change`。已做最小兼容：

- `pages/cart_drawer.py`：新增 `is_cart_mutation_response()`，同时接受 `/cart/change` 与 `/cart/update` 的 POST。
- `tests/website_smoke_v1_cases.py`：多商品移除的响应等待复用同一 helper。
- `tests/test_cart_quantity_click_recovery.py`：补充两个端点的单元测试。

#### 5.3.2 抽屉 Remove 被主题隐藏

Symmetry 的 `.cart-item__remove` 在抽屉内全局 `display:none`；`.cart-form .cart-item__remove` 只在宽度 ≥768 的完整购物车页显示。抽屉内真实可用的移除路径是 qty=1 时点击 `a.quantity-down`（`/cart/update.js` 置 0）。当前 Full 契约只移除 qty=1 的行，因此站点配置将 `cart.remove` 指向 `a.quantity-down`；未来若要移除 qty>1 的行，需要重新评估这个语义。

#### 5.3.3 单色商品不显示 Color 行

Symmetry 在购物车抽屉里对单色商品只显示 Size（或无变体行），不显示 Color。Full 的 Browse 首卡如果来自单色商品，`WSMOKE-CART-02` 会得到空 `cart_color`。解决方式是把 Browse 导航目标改为首卡为多色商品的 `Wedding Guest Dresses`；Direct P1/P3 也都是多色商品。这是配置选择，不是选择器缺陷。

#### 5.3.4 原生 Size picker 在 ATC 表单之外

Symmetry 把 `variant-picker`（含原生 Color / Size fieldset）和 `form.js-product-form` 渲染成同级节点，二者都在 `product-form.js-product` 内，但 Size fieldset 不在 ATC form 内，Size radio 也没有 `form` 属性。现有 `SizeOptionResolver` 只接受“同表单”关联，因此原生 Size 组会被判定为 `size_group_detected=false`。

已增加配置化共享作用域：

- `pages/size_option_resolver.py`：模型可选 `purchase_scope_selector`；当表单关联不成立时，要求 group 与 purchase area 的 `closest(scope)` 解析为同一个元素。
- `pages/size_readiness_probe.py`：`SIZE_READINESS_DOM` 使用同一 scope 规则，避免 readiness 与 actual selection 行为不一致。
- `tests/test_size_option_resolver.py`：新增“同一 product-form 接受 / 不同 product-form 拒绝”两个测试。
- `configs/sites/monlaura.yaml`：P3 `native_color_size` profile 配置 `purchase_scope_selector: "product-form.js-product"`。

修复后 Full P3（`color_size_variant`）在 Desktop/Mobile 均通过。

#### 5.3.5 Mobile 选色瞬时重渲染

早期 Full 的 Mobile P3 曾出现一次 `Locator.get_attribute: Timeout 250ms`（`DIRECT_PDP_COLOR_SELECTION_FAILURE`），截图显示 PDP 正常、颜色/尺码已选。原因是 WebKit 在选色后替换颜色子树，250ms 的原地 probe 落在 DOM 替换窗口。已给 `ProductPage.select_color()` 增加一次有界重试（300ms 后重解析）；随后连续两次 Full 均通过。该问题仍建议在 CI 稳定性观察中留意。

#### 5.3.6 plugin-color 调研（未找到可用商品）

为了确认 `color_size_plugin` 是否可覆盖，扫描了完整目录（`/products.json`，2448 个商品）并检查了所有没有原生 Color option 的 PDP：

- `Color` 原生变体：2325 个（仅 Color）、78 个（Color+Size）、20 个（Size+Color）等；
- 无原生 Color 的商品共 23 个，其中 18 个是 Title 类饰品、1 个 Style 手袋、1 个 Time Frame 加急服务、1 个 AMOUNT 附加费、1 个 `Colo` 拼写变体、1 个 `color` 小写原生变体；
- 真正出现 `properties[Color]` + `.shopify-color-selector` 的只有 4 个 **Fabric Swatch**：`satin-fabric`、`chiffon-fabric`、`satin-fabric-by-the-1-2-yard`、`chiffon-fabric-by-the-1-2-yard`；
- 这 4 个商品均没有 `properties[Size]`、`.shopify-size-selector` 或任何可见 Size 控件，不能作为 Full 的“Color+Size 双属性”样本。

结论：**没有可用的 `color_size_plugin` 商品**，Monlaura Full 保持 P1 `color_variant_size_plugin` + P3 `color_size_variant` 的 2 模型覆盖；不为了凑模型再引入无 Size 的 Fabric Swatch。

#### 5.3.7 Facebook `/tr/` beacon 302

Jenkins 首跑 Readonly #1 的 Mobile 阶段业务用例全部 PASS，但收尾时 Facebook
`POST https://www.facebook.com/tr/` beacon 在 Jenkins 出口返回 302 到同一 `/tr/`
路径，被 Request Boundary 判为 `REDIRECT_UNSUPPORTED` / gating。该请求是第三方
遥测，不是业务导航或写入。

已按 Google conversion 的同类边界做法增加精确规则：

- `utils/request_boundary.py`：仅接受 `https://facebook.com|www.facebook.com` 上的
  `POST /tr/` 且 3xx 返回同一 host/path 的情况，记录
  `FACEBOOK_TRACKING_RETURN_READ_SUPPRESSED`，不发送下一跳，且非 gating；
- `tests/test_request_boundary_network.py`：覆盖精确 beacon 接受、200/未知 host/错误 path 拒绝；
- README 已记录该规则。

修改后 Jenkins 需要重新跑 Readonly/Full；本地 `test_request_boundary_network.py`
147 passed。

### 5.4 离线回归

- `python -m pytest -q`：**1413 passed, 3 skipped**。
- 站点配置静态校验：`SITE_CONFIG_VALIDATION PASS site=monlaura schema_version=1`（readonly / full capability gate 均通过）。

## 6. 风险与待确认

| 项 | 需要确认 / 风险 |
| --- | --- |
| Cloudflare 出口 | 当前本地出口 signed Playwright 可用；Jenkins/CI 出口需要实测。若出现 403 challenge，按 NAFORI 的方式做 allowlist。 |
| 凭证过期 | `expires=2027-02-01T07:17:40Z`；到期前更新 `MONLAURA_US_SHOPIFY_*`。 |
| 主题漂移 | Symmetry 升级可能改变 `.style-select-item`、`fieldset.option-selector`、`cart-drawer`、`body.show-search` 等；升级后复跑 Readonly/Full。 |
| 原生 Size 作用域 | P3 依赖 `product-form.js-product` 作为共享 scope；若主题改变 variant-picker/form 的层级，需要重新确认 scope selector。 |
| 单色商品 | 抽屉不显示 Color；Browse 必须保持首卡多色的 Collection，Direct/Full 样例也保持多色。 |
| 抽屉 Remove | 主题隐藏 Remove；当前使用 qty=1 的减号语义。移除 qty>1 或多行时需扩展。 |
| 自动折扣 | `First Order 10% Off` 自动生效；不要直接把 PDP 单价和 Checkout 总价做相等断言，框架使用 discounted unit/final。 |
| Predictive | 本次未读到可读建议；搜索提交不依赖 predictive。 |
| Sort / Filters | `filter-container` 存在但未纳入 smoke；未发现原生 Sort select。 |
| Mobile 颜色重渲染 | 已加一次有界重试；仍需 CI 观察是否出现 `DIRECT_PDP_COLOR_SELECTION_FAILURE`。 |
| Checkout express | 观察到的 checkout 无 `#express-checkout-heading`；当前仅做可选观察，不配置。 |
| 商品样本 | P1/P3 与 Browse/Search 样本 URL 为当前在售商品；下架或改 handle 后需要替换。 |
| 第三模型 | 全目录 2448 个商品中，plugin-color 只出现在 `satin-fabric` / `chiffon-fabric` 等 4 个 Fabric Swatch，且都没有 Size；没有可同时覆盖 Color+Size 属性的商品，因此 `color_size_plugin` 暂不覆盖。 |

## 7. CI 接入状态

1. **保留 signed access 与出口**：本地已通过；Jenkins 首跑时确认出口能拿到 200，必要时加入 Cloudflare allowlist。
2. **CI 站点配置（已完成，2026-12-10）**：
   - `scripts/run_smoke_ci.py` 的 `SITES` 已增加 `monlaura`，Full 启用 `--traffic-inventory`；
   - 已新增 `Jenkinsfile.readonly.monlaura` / `Jenkinsfile.full.monlaura`；
   - `ci/smoke_pipeline.groovy` 已接受 `monlaura`；
   - Jenkins credentials 已存在：`MONLAURA_US_SHOPIFY_SIGNATURE`、`MONLAURA_US_SHOPIFY_SIGNATURE_INPUT`、`MONLAURA_US_SHOPIFY_SIGNATURE_AGENT`；
   - 已增加 `tests/test_monlaura_config.py`，并更新站点参数化的 CI/结果测试与 README/站点表。
3. **Jenkins 任务（已创建并切回 main）**：
   - `Monlaura - Website Smoke - Readonly`：`Jenkinsfile.readonly.monlaura`，`H 2-23/4 * * *`，`SMOKE_VIEWPORT` 可选 both/desktop/mobile；
   - `Monlaura - Website Smoke - Full`：`Jenkinsfile.full.monlaura`，`H 19 * * *`，`SMOKE_VIEWPORT` 可选 both/desktop/mobile；
   - feature branch 首跑：Readonly **#2 SUCCESS（22/22）**，Full **#3 SUCCESS（38/38，schema 38/38）**，Framework **PR-43 #3 PASS**；
   - 合并 PR #43 后两个任务已切回 `*/main`，后续按各自 cron 运行。
4. **稳定性基线**：至少保留一次完整 Readonly/both 和两次连续 Full/both；目前本地已完成两次连续 Full，Jenkins feature branch 已完成首轮 Readonly/Full。CI 上继续按项目现有稳定性规则记录。

## 8. 结论

MONLAURA 是 Shopify Symmetry 8.1.0 站点，页面结构与现有配置化页面对象兼容。当前配置下：

- Readonly both：**22/22 PASS**；
- Full both：**连续两次 38/38 PASS**，0 unexpected / high-risk mutation；
- Full 覆盖 **2 种商品模型**：P1 `color_variant_size_plugin`（属性 Size），P3 `color_size_variant`（原生 Color+Size）；
- Checkout 可进入并完成核心区块、Order summary、价格/数量/颜色/尺码一致性校验；
- 四个代码兼容点已解决：`/cart/update.js` 购物车变更响应、原生 Size picker 的共享作用域关联、Mobile 选色瞬时重渲染的有界重试、Facebook `/tr/` beacon 的非 gating 抑制；
- 抽屉隐藏 Remove、单色商品不显示 Color 通过站点配置和样本/Collection 选择规避，后续需在 CI 稳定性观察中确认。

当前没有阻塞性的选择器或业务问题。CI 任务、凭据与 feature branch 首跑均已完成，两个任务已切回 `*/main`；后续按计划运行并持续观察稳定性。

## 附录：站点配置

已验证配置见 [configs/sites/monlaura.yaml](../configs/sites/monlaura.yaml)。
