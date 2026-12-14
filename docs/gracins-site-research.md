# GRACINS 站点接入调研

- 调研日期：2026-12-12 ~ 2026-12-13
- 目标站点：<https://www.gracins.com/>
- 调研范围：只读 DOM / 页面能力 / 访问策略 / 本地 Readonly 与 Full 试跑 / 配置与兼容性修复
- 结论：**GRACINS 可接入。最终配置下 Readonly both 22/22 PASS，Full both 44/44 PASS；0 unexpected / high-risk mutation。** Full 已覆盖 3 种商品模型：P1 `color_variant_size_plugin`、P2 `color_size_plugin`、P3 `color_size_variant`。已发现并处理四个主要兼容点：Home 首访 EcomSend 优惠弹窗、Cloudflare JSD 脚本 302、Shop 登录 iframe 跨域跳转、购物车数量变更后的行 key 异步刷新；另将购物车已移除但隐藏残留的行按 `:visible` 计数。已通过 PR **#45** 接入 Jenkins/CI；PR **#46** 修复移动端搜索抽屉打开时首访 EcomSend 弹窗抢占焦点导致的 `Search input not focusable`，main 上 Readonly **22/22**、Full **44/44** 通过。

## 1. 站点概况

| 项目 | 结果 |
| --- | --- |
| 平台 | Shopify |
| Shopify shop | `gbxacw-ir.myshopify.com` |
| 主题 | Mr Parker `12.0.1`（theme id `170595057753`，theme_store_id `567`） |
| 前台域名 | `https://www.gracins.com` |
| CDN / 边缘 | Cloudflare |
| 语言 / 币种 / 国家 | `en` / `USD` / `US`（checkout 路径为 `en-us`） |
| 首页 body class | `gridlock template-index index ... theme_store_id_567 gm-theme-version-12` |
| 商品总量 | `/products.json` 共 **6513** 个商品 |
| 原生选项分布 | 仅 Color：6369；Color + Size：105；无原生 Color/Size：39 |
| 目标 Collection（Browse） | `/collections/prom-dresses`，40 张卡/页，首卡为多色商品 |
| Readonly Direct PDP | `/products/tulle-a-line-spaghetti-straps-prom-dresses-sequin-embroidery-tiered-evening-gowns-gracz2633` |
| Full P1 | 同上（原生 Color + 属性 Size，促销价） |
| Full P2 | `/products/romantic-floral-embellished-strapless-corset-mini-dress-soft-solid-fabric-structured-boned-bust-short-floral-appliques-sweetheart-neck-homecoming-dresses-gra0k1180138`（SKU `GRA0B1180138`，属性 Color + 属性 Size） |
| Full P3 | `/products/dazzling-mermaid-halter-floor-length-prom-dresses-with-beaded-graczj2683`（原生 Color + 原生 Size） |
| 搜索 | `q=dress` 返回 1002 个结果；结果页 24 张卡/页 |
| Collection 筛选 / 排序 | 未发现可用的筛选面板或原生 Sort 控件；配置为 `filters: false`, `sort: false` |
| 自动折扣 | 购物车自动应用 `$25 Off on $189+`（本次样本）；也可能出现 `$50 Off on $349+` |

Mr Parker 12.0.1 是 Clean Canvas 的 Mr Parker 主题，页面对象大部分可按现有配置复用。商品选项模型以“原生 Color 变体 + 属性 Size”为主；105 个商品同时使用原生 Color + 原生 Size。P2 商品 `GRA0B1180138` 的特点是：商品数据里只有 1 个原生 Color（Pink）占位，但 PDP 实际渲染的是 `.shopify-color-selector[data-color-type="fabric"]`，有 76 个 `properties[Color]` 选项，并叠加 `properties[Size]`，因此属于 `color_size_plugin`。最初只按 `/products.json` 的原生 option 数量扫描，会漏掉这类“单原生 Color 占位 + 属性 Color”商品；后续以 PDP 的 `properties[Color]` / `properties[Size]` 为准。Full 现覆盖 3 种模型。

> 说明：`/collections/wedding-guest-dresses` 的首卡是单色商品，Browse 不能直接复用它；`prom-dresses` 首卡为 10 色商品，适合验证购物车 Color 行。`new-in-dresses` 首卡是原生 Color + 原生 Size 商品。

## 2. 访问与反爬

### 2.1 现象

- 未签名 HTTP 访问首页、`/cart.js`、`/products.json` 均返回 `200`；未签名 Playwright Chromium / WebKit 也能正常加载页面。
- 使用 `GRACINS_US_SHOPIFY_*` signed request 访问首页与 `/cart.js` 同样返回 `200`；双端 signed 浏览器访问正常。
- Cloudflare 会注入一个 **JSD 探测脚本**，首跳为：

```text
GET /cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=...
302 -> /cdn-cgi/challenge-platform/h/b/scripts/jsd/<hash>/main.js?ray=...
200
```

该脚本是 Cloudflare 的被动 JS 探测，不是挑战页；页面本身仍是正常 `200`。但它会触发 Request Boundary 的“子资源重定向 fail closed”规则，最初表现为 `REDIRECT_UNSUPPORTED`，导致 Readonly/Full 在开始阶段直接 `RUNTIME_ERROR`。

### 2.2 凭证

本地凭证文件：`C:\Users\33797\.shopify-monitor\gracins-secrets.ps1`

| 项目 | 值 |
| --- | --- |
| 环境变量前缀 | `GRACINS_US_SHOPIFY_` |
| 三件套 | `SIGNATURE` / `SIGNATURE_INPUT` / `SIGNATURE_AGENT` |
| 当前 `created` | 2026-12-03T07:18:09Z |
| 当前 `expires` | **2027-02-01T07:18:09Z** |
| `allowed_hosts` | `gracins.com`, `www.gracins.com` |

`python scripts/validate_site_access.py --site gracins --viewport both` 结果：PASS（双端 `/cart.js` 200、三件套完整、未过期、Host 隔离通过、不打印凭证）。

### 2.3 访问策略结论

- 站点当前 **unsigned 也能工作**，但保留 `access.mode: signed_request`，与项目其它站点及 CI 安全契约一致。
- Cloudflare 的 JSD 脚本重定向不能简单 abort：abort 后虽然大部分页面仍可加载，但在多商品/连续导航场景会放大 document 请求的 transport 抖动。最终改为把已知的 JSD 302 **释放给浏览器**（`CLOUDFLARE_CHALLENGE_SCRIPT_REDIRECT_RELEASED`），让 JSD 正常完成；该事件标记为非 gating。
- JSD 脚本随后发出的 `POST /cdn-cgi/challenge-platform/.../jsd/oneshot/...` 被 Mutation 审计识别为“非业务请求”，不进入 UNEXPECTED/HIGH_RISK。
- Shop 的嵌入式登录 iframe 从 `/services/login_with_shop/authorize` 跳到 `shop.app/accounts/pre_auth`，属于第三方 auth frame，不是 storefront 导航；该路径不注入 signed headers，交给浏览器处理。
- signed `route.fetch` 的 document 超时从 15s 放宽到 **45s**（子资源仍为 15s）；该站点 PDP 图片多、页面重，15s 经常不够，容易产生 `REQUEST_TRANSPORT_FAILED` 抖动。

## 3. 页面与选择器

以下选择器均在 Chromium 1440×900 与 WebKit iPhone 14 上实际验证；数量为本次页面实测值。

### 3.1 Home

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| logo | `#logo a:visible` | Header 中可见 logo；desktop/mobile 各有一份 |
| search（desktop） | `header button.header-search__trigger:visible` | `aria-label="Search our store"`，打开 `<dialog>` |
| search（mobile） | `button[aria-label="Open navigation"]:visible` | 移动搜索入口在导航抽屉内；SearchPage 用 `navigation_drawer` 打开 |
| cart | `button[aria-label="Open cart"]:visible` | 打开 `#slideout-ajax-cart` |
| overlay dismiss | `.react-responsive-modal-modal .ecomsend__Modal__CloseButton` | 首访 EcomSend 10% 优惠弹窗的真实关闭控件 |

EcomSend 弹窗约在 Home DOM 完成后 **6.6s** 出现，会拦截搜索、导航 hover/点击和 ATC。配置为 `pages.home.selectors.blocking_overlay_dismiss`，由 `utils/browser.py` 安装 page 级 locator handler；handler 使用原生 DOM click 触发 React 关闭，避免真实指针点击被搜索对话框/其它 overlay 拦截。弹窗关闭后同一浏览器会话不再出现。

### 3.2 Search

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| container（desktop） | `dialog#header-search-panel` | 头部搜索对话框 |
| open_state（desktop） | `dialog#header-search-panel[open]` | 打开后设置 `open` 属性 |
| input（desktop） | `.header-search__input` | `name=q`，placeholder `Search` |
| close（desktop） | `.header-search__close` | `aria-label=Close` |
| predictive（desktop） | `.header-search__results` | 输入后出现建议 |
| container（mobile） | `#slideout-mobile-navigation` | 移动导航抽屉 |
| open_state（mobile） | `#slideout-mobile-navigation:popover-open` | 打开后进入 popover 顶层 |
| input（mobile） | `#search-mobile-navigation` | 抽屉内搜索输入框 |
| close（mobile） | `#slideout-mobile-navigation button[aria-label="Close navigation"]` | 关闭抽屉 |
| predictive（mobile） | `#predictive-search` | 抽屉内建议容器 |
| results_grid | `#searchResultsWrapper` | 正向结果与空结果共用 |
| result_card | `#searchResultsWrapper .product-index` | 搜索结果卡 |
| result_link | `#searchResultsWrapper a[href*="/products/"]` | 搜索页标题链接没有主题 class；图片链接与标题链接都可进入 PDP |
| no_results | `#searchResultsWrapper` | 零结果文案为 `No results. Use fewer filters or clear all` |
| no_results_text | `No results.` | 空态判定 |

实测：
- Desktop：搜索打开、输入 `dress`、Enter 提交，`/search?q=dress&options%5Bprefix%5D=last`，24 张结果卡。
- Mobile：打开导航抽屉，输入 `dress`，Enter 提交，同样 24 张结果卡。
- 搜索结果页标题链接没有 `js-product--details-link` class；使用通用 `a[href*="/products/"]` 可稳定打开首卡。

### 3.3 Navigation

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| header | `header.header__wrapper` | 实际站点头部 |
| desktop_menu | `header ul.gm-menu.gm-menu-trigger-hover` | Globo 桌面菜单，8 个一级项 |
| desktop_menu_item | `header ul.gm-menu.gm-menu-trigger-hover > li.gm-item` | 8 个 |
| desktop_target_parent | `header ul.gm-menu.gm-menu-trigger-hover > li.gm-item > a.gm-target[href="/collections/occassion-dresses"]` | `Occasion` 顶级入口；hover 展开 |
| mobile_trigger | `button[aria-label="Open navigation"]:visible` | 移动端汉堡 |
| mobile_drawer | `#slideout-mobile-navigation` | 移动导航抽屉 |
| mobile_drawer_open | `#slideout-mobile-navigation:popover-open` | 打开后 popover 状态 |
| mobile_menu | `#slideout-mobile-navigation ul.gm-menu.gm-menu-mobile` | Globo 移动菜单（JS 渲染后替换服务端 menu） |
| mobile_menu_item | `#slideout-mobile-navigation ul.gm-menu.gm-menu-mobile > li.gm-item` | 8 个 |
| mobile_close | `#slideout-mobile-navigation button[aria-label="Close navigation"]` | 关闭抽屉 |
| mobile_target_parent | `span.gm-retractor[aria-label="Occasion submenu"]` | accordion 展开控件；点击父级 `<a>` 会导航而不是展开 |
| target_collection | `a[title="Prom Dresses"][href="/collections/prom-dresses"]` | 相对当前 primary menu；`Occasion` 下的直接子项 |

实测：
- Desktop hover `Occasion` 后 `Prom Dresses` 可见，真实点击进入 `/collections/prom-dresses`。
- Mobile 打开抽屉后点击 `span.gm-retractor`，父级 `li` 获得 `gm-visible gm-active`，`Prom Dresses` 可见；目标链接带 `target="_blank"`，`NavigationPage` 会采用新标签页。
- 移动抽屉还包含一份服务端 `ul.menu__list` 菜单，但 Globo 渲染后替换为 `gm-menu`；当前配置使用更稳定的 Globo 结构。

### 3.4 Collection

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| product_grid | `#main-collection-product-grid` | 40 张卡/页 |
| product_card | `#main-collection-product-grid .product-index` | 商品卡 |
| product_link | `a.js-product--details-link` | Collection 标题链接 |
| product_title | `a.js-product--details-link` | 标题文本 |

`/collections/prom-dresses` 首卡为 `tulle-a-line-spaghetti-straps-prom-dresses-sequin-embroidery-tiered-evening-gowns-gracz2633`（10 色，属性 Size），适合 Browse 的“首卡有色控”条件。

### 3.5 Product

| 名称 | 选择器 / 配置 | 说明 |
| --- | --- | --- |
| purchase_area | `form.product_form.js-prod-form-submit` | ATC 表单 class 稳定；`id` 是动态 `product-form-buttons-template--...` |
| title | `h1.product-title` | `h1.product__section-title.product-title` |
| price | `#product-price .price-item--sale, #product-price .price-item--regular` | 促销商品优先读取 sale；非促销回退 regular |
| gallery | `.product__section-images` | `js-product-gallery` 主图容器 |
| color（P1/P3） | `.product__variants-swatches .swatches__container[data-option-index="1"]` | 原生 Color radio + 可见 `label.swatches__form--label` |
| color（P2） | `.shopify-color-selector[data-color-type="fabric"]` | 属性 Color picker；76 个 `properties[Color]` radio + 可见 `label.color-select-item` |
| color control | `associated_label` | 点击 label，验证 radio `checked` |
| add_to_cart | `#addToCart` | `Add to Cart` 普通按钮 |
| 属性 Size group | `.shopify-size-selector[data-size-type="general_size"]` | P1/P2/Readonly；含 Custom Size |
| 属性 Size option | `input[type="radio"][name="properties[Size]"]` | 隐藏 radio，外层可见 `label.style-select-item` |
| 属性 Size model | `SIZE_MODEL_04` / associated_label | option 的 `form` 指向 ATC 表单，form 关联可通过 |
| P2 Size model | `GRACINS_PLUGIN_COLOR_SIZE` / associated_label | 属性 Color + 属性 Size；共享 `div.product__section-content` |
| 原生 Size group | `.swatches__container[data-option-index="2"]` | P3；原生 Size radio + 可见 label |
| 原生 Size option | `input[type="radio"][name="size"]` | option 的 `form` 指向 variant picker form，不在 ATC form 内 |
| 原生 Size model | `GRACINS_NATIVE_COLOR_SIZE` / associated_label | 需要 `purchase_scope_selector: div.product__section-content` |
| custom size | `#custom-size-form` | 仅属性尺码模型；选择 Custom Size 后启用 |
| custom fields | `#custom-size-form input[type="number"]` | Bust / Waist / Hips / Hollow to Floor / Height |

关键实现点：
- P1 的属性 Size radio 带 `form="product-form-buttons-template--...__main"`，直接指向 ATC 表单；`SizeOptionResolver` 的 form 关联检查可满足。
- P2 的 `properties[Color]` 与 `properties[Size]` radio 也都带 `form="product-form-buttons-template--...__main"`；可见控件是包裹 radio 的 `label.color-select-item` / `label.style-select-item`。P2 商品有一个仅 1 值的原生 Color（Pink）占位，但业务颜色是属性 Color，不能按原生 Color 变体处理。
- P3 有两个 `form.product_form`：variant picker form 与 ATC form。原生 Size radio 的 `form` 指向 variant picker，而 ATC 在另一个 form；两者共享 `div.product__section-content`，因此配置 `purchase_scope_selector`。
- 原生 Color/Size 与属性 Color/Size 的 radio 都隐藏，实际控件是关联 label；`associated_label` 策略双端均可选择并验证 `checked`。
- Custom Size 是属性尺码，不进入 Shopify variants；框架不会自动选择 Custom Size，只验证普通尺码。
- P1：促销价 `$199.99`，10 个颜色，属性 Size；P2：`$159.99`，76 个属性颜色，16 个属性 Size（含 Custom Size）；P3：促销价 `$229.99`，11 个颜色，12 个原生 Size。Readonly 使用 P1。
- Full 覆盖 3 种模型：P1 `color_variant_size_plugin`、P2 `color_size_plugin`、P3 `color_size_variant`。P2 的 ATC 实测提交 `properties: {"Color":"Black","Size":"US2"}`，购物车正确显示 Color/Size。

### 3.6 Cart

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| drawer | `#slideout-ajax-cart` | 原生 `<dialog>` 抽屉 |
| drawer_open | `#slideout-ajax-cart[open]` | 打开后设置 `open` 属性 |
| cart_item | `.ajax-cart__cart-item:visible` | 主题删除行后仍保留隐藏的 `<ul>`；必须只统计可见行 |
| item_title | `.ajax-cart__title a` | 商品标题链接 |
| variant_properties | `.ajax-cart__cart-variants` | 含 `Color: Fuchsia` 与 `Size: US2` |
| remove | `li.ajax-cart__item-remove.js-cart-remove` | 可见关闭图标 |
| quantity_input | `.ajax-cart__qty-input` | `name=updates[]` |
| quantity_plus | `.ajax-cart__qty-control--up` | 主题 `+` |
| quantity_minus | `.ajax-cart__qty-control--down` | 主题 `-` |
| subtotal | `.ajax-cart__final-details .subtotal .js-cart-subtotal` | 折扣前 Subtotal（如 `$199.99`） |
| checkout_button | `input#checkout` | 抽屉内标准 `Check Out` submit |

实测：
- ATC 使用 `POST /cart/add.js`；数量/移除使用 `POST /cart/change.js`（现有 `is_cart_mutation_response` 已接受 `/cart/change`）。
- 删除商品后后端 Cart 为空，但抽屉仍保留隐藏的商品 `<ul>`，同时显示 `Your cart is currently empty`；`cart_item` 使用 `:visible` 后计数为 0。
- 购物车行 key 会随数量变化（例如 `...:260a7505...` → `...:0cba1130...`）。主题的 AJAX 视图刷新会异步更新 quantity input 的 `data-item-key`；如果下一次点击发生在此之前，`updateItem` 先 GET `/cart.js` 但找不到旧 key，于是不会发 `/cart/change.js`，表现为数量点击超时。已在 `CartDrawer._click_quantity_control` 中增加 `_wait_quantity_key_sync`：等待 input 的 `data-item-key` 与 `/cart/change` 响应的目标行 key 一致后再继续。
- 自动折扣会使 PDP 单价与购物车 final price 不同；Full 的价格断言已按 discounted unit/final 处理。

### 3.7 Checkout

| 名称 | 选择器 | 说明 |
| --- | --- | --- |
| root | `main#checkout-main` | 已验证 |
| contact | `#contact` | 已验证 |
| delivery | `#deliveryAddress` | 已验证 |
| email | `#email` | 只做存在性检查 |
| shipping_form | `#shippingAddressForm` | 已验证，不填写 |
| express | `#express-checkout-heading` | 观察到的 Express checkout 标题；仅可选观察 |

实测：从抽屉点击 `input#checkout` 进入 `https://www.gracins.com/checkouts/cn/<token>/en-us?...`；`checkout-main`、`contact`、`deliveryAddress`、`email`、`shippingAddressForm`、`express-checkout-heading` 均存在；Order summary / Shopping cart / Cost summary 可读。未填写地址，未点击快捷支付/支付，未提交订单。

## 4. 能力评估

| 能力 | 结论 | 依据 |
| --- | --- | --- |
| Readonly Direct | 可支持 | Direct PDP + Color/Size 选择 + ATC 可用 |
| Readonly Search | 可支持 | 双端搜索打开、提交、24 张结果卡、首卡 PDP 可打开 |
| Readonly Browse | 可支持 | Home / Globo 导航 / Prom Dresses / 首卡多色 PDP 均通过 |
| Full Cart | 已通过 | ATC、颜色/尺码/价格、1→2→1、移除、Checkout 入口 |
| Full Checkout | 已通过 | 核心区块、Order summary、数量/颜色/尺码/价格一致 |
| Full 模型覆盖 | 3 种 | P1 `color_variant_size_plugin`；P2 `color_size_plugin`；P3 `color_size_variant` |
| Custom Size | 支持，但 smoke 不自动选择 | 属性模型的 5 个测量字段存在；框架禁止自动选择 custom size |
| Collection filters | 未配置 | 未发现可用筛选面板 |
| Collection sort | 未配置 | 未发现原生 Sort 控件 |
| Predictive search | 已观察 | Desktop `.header-search__results`，Mobile `#predictive-search`；正式 Search 仍用 Enter 提交 |
| Checkout express | 已观察 | `#express-checkout-heading` 存在；当前不点击 |

## 5. 本地试跑结果

### 5.1 Readonly

| 视口 | 结果 | 说明 |
| --- | --- | --- |
| Desktop（Chromium / 1440×900） | **11/11 PASS** | 0 mutation violation |
| Mobile（WebKit / iPhone 14） | **11/11 PASS** | 0 mutation violation |
| 合计（both） | **22/22 PASS** | 最终配置 |

结果文件：`artifacts/website-smoke-readonly-v1/gracins/20261213_220602_4f617c1b73a6/results.json`

### 5.2 Full

| 运行 | Desktop | Mobile | 合计 | Mutation |
| --- | --- | --- | --- | --- |
| Full both `20261213_214948_3a68c6e15592` | 22/22 PASS | 22/22 PASS | **44/44 PASS** | EXPECTED=34，UNEXPECTED=0，HIGH_RISK=0，BLOCKED=0 |
| Full desktop `20261213_214151_71c00c7e7b56` | 22/22 PASS | — | 22/22 PASS | EXPECTED=17，UNEXPECTED=0，HIGH_RISK=0 |

Full both 为 `TRANSACTIONAL_SAFE`，Pre-clean PASS、Cleanup PASS，Checkout 正常进入并完成核心校验。

在加入 P2 前，曾出现两次 Desktop Full 的 P1/Search-04 readiness 超时；定位为该站点在当前出口下偶尔需要 >15s 才能完成 PDP variant 控件 hydration（`initial` 阶段本身可占 12–15s）。已通过站点级 `pages.product.readiness_timeout_ms: 30000` 保留有界余量；设置后 Desktop 连续通过 22/22，Full both 44/44。另有一次 Mobile Full 首跑 `WSMOKE-SEARCH-01` 出现瞬时 `Search input not focusable`，后续在 Jenkins Readonly **#3** 复现并定位：Home 首访 EcomSend 弹窗在移动搜索抽屉打开后出现并抢占焦点；搜索页关闭弹窗时使用真实指针点击，而移动导航是 light-dismiss popover，点击弹窗外区域会连抽屉一起关闭，输入框隐藏后 `fill()` 报 `element is not visible`。已由 PR **#46** 改为元素级 DOM click，并在焦点校验前关闭弹窗、短暂重试；main 上 Readonly **#5** 22/22、Full **#3** 44/44 通过。

### 5.3 离线回归

- `python -m pytest -q`：**1444 passed, 3 skipped**（PR #45 时核心兼容修改后）；PR #46 新增 2 个 focus/overlay 参数化用例，Framework CI branch 与 PR-merge 均 PASS。
- `tests/test_gracins_config.py`：6 passed（含 P2 `color_size_plugin`、30s readiness 与搜索弹窗 close selector 契约）。
- 站点配置静态校验：`SITE_CONFIG_VALIDATION PASS site=gracins schema_version=1`。
- 站点访问校验：PASS（desktop + mobile）。

## 6. 兼容点与代码修改

### 6.1 Home 首访 EcomSend 优惠弹窗

现象：Home 加载约 6.6s 后出现 `10% OFF First Order` EcomSend 弹窗；会拦截搜索入口、导航 hover/点击和部分 ATC。

处理：
- `configs/sites/gracins.yaml` 在 `pages.home.selectors.blocking_overlay_dismiss` 配置 `.react-responsive-modal-modal .ecomsend__Modal__CloseButton`。
- `utils/browser.py` 新增 `install_blocking_overlay_handler()`，在 `create_browser()` 创建 page 后安装 locator handler。
- Handler 使用元素级 `locator.evaluate("el => el.click()")` 触发关闭按钮的原生 DOM click，而不是 Playwright 真实指针 click；真实 click 可能被搜索对话框或其它顶层 overlay 拦截，DOM click 能触发 EcomSend 的 React 关闭逻辑。
- 搜索页在 `pages.search.selectors.blocking_overlay_dismiss` 复用同一关闭控件；`SearchPage._dismiss_blocking_overlay()` 同样使用 DOM click。移动导航是 light-dismiss popover，真实指针点击弹窗外区域会连搜索抽屉一起关闭，导致后续输入框不可见。
- `SearchPage.validate_input_usable()` 在焦点校验前先关闭抢焦点的弹窗，并在 drawer 动画未结束时短暂重试 focus。
- 该能力只在配置了该 selector 的站点启用，不影响现有站点。

### 6.2 Cloudflare JSD 脚本重定向

现象：`GET /cdn-cgi/challenge-platform/scripts/jsd/main.js` 返回 302 到同源版本化路径；原 Request Boundary 将子资源重定向视为 gating，直接失败。

处理（`utils/request_boundary.py`）：
- 新增 `is_verified_cloudflare_challenge_script_return()`，只接受：GET、script、非导航、HTTPS 同源、query 完全一致、源路径固定 `/cdn-cgi/challenge-platform/scripts/jsd/main.js`、目标路径固定 `/cdn-cgi/challenge-platform/h/<segment>/scripts/jsd/<segment>/main.js`。
- 匹配后记录 `CLOUDFLARE_CHALLENGE_SCRIPT_REDIRECT_RELEASED`（非 gating），并把原始 302 交还浏览器，让 JSD 正常完成；不再 abort。
- `utils/readonly_mutation_guard.py` 将 `/cdn-cgi/challenge-platform/` 加入 `NON_BUSINESS_MUTATION_PATH_PREFIXES`，避免 JSD 的 oneshot POST 被计为 UNEXPECTED_MUTATION。
- 新增单元测试覆盖精确形状/错误 host/query/method/resource type。

### 6.3 Shop 嵌入式登录 iframe

现象：`/services/login_with_shop/authorize` → `shop.app/accounts/pre_auth` 的 child-frame 导航被 signed 边界判为 `REDIRECT_ORIGIN_DENIED`。

处理：
- `utils/request_boundary.py` 新增 `is_shop_service_request()`，`/services/login_with_shop/` 请求不注入 signed headers，由浏览器正常处理。
- 该路径是 Shopify 的第三方 auth service，不是 storefront 内容；不会把 signed headers 带到 `shop.app`。

### 6.4 document signed transport 超时

现象：`route.fetch` 固定 15s；Gracins PDP 图片多、页面重，document 偶发超时并被判为 `REQUEST_TRANSPORT_FAILED`。

处理：
- `utils/request_boundary.py`：document / navigation 使用 **45s**，其它请求保持 15s。
- 新增 `FETCH_TIMEOUT` / `NET_ABORTED` / `NET_ERROR` 固定错误分类，便于后续定位。
- 新增单元测试验证 document 与 image 的超时选择。

### 6.5 购物车数量 key 异步刷新

现象：主题在数量变化后异步刷新抽屉；`data-item-key` 未刷新前点击 `-`，`updateItem` 只发出 `/cart.js`，找不到行 key，不再发 `/cart/change.js`，Full 的数量用例超时。

处理：
- `pages/cart_drawer.py` 新增 `_wait_quantity_key_sync()`：当 input 暴露 `data-item-key` 时，等待其等于 `/cart/change` 响应中的目标行 key；最多 10s。
- `_click_quantity_control` 在数量响应和 DOM 变化后调用该同步，再进入 `settle_quantity_promotion`。
- 诊断中记录 `quantity_key_sync=MATCH/TIMEOUT/NOT_APPLICABLE`。

### 6.6 已移除购物车行仍隐藏残留

现象：删除后后端 Cart 为空，抽屉显示空态，但 `.ajax-cart__cart-item` 仍留在 DOM 中（不可见）。

处理：
- `configs/sites/gracins.yaml` 的 `cart.cart_item` 使用 `.ajax-cart__cart-item:visible`；删除后可见行计数为 0，符合 Full 契约。

### 6.7 搜索结果链接无主题 class

现象：搜索页标题链接没有 `js-product--details-link` class（Collection 页有）。

处理：
- `search.result_link` 使用 `#searchResultsWrapper a[href*="/products/"]`，首卡图片/标题链接均可打开 PDP。

### 6.8 商品模型与 scope

- P1 属性 Size 的 radio `form` 直接指向 ATC form，按现有 `SIZE_MODEL_04` 即可。
- P2 的可见颜色是 `.shopify-color-selector[data-color-type="fabric"]` 下的 `properties[Color]`；不能因为商品数据里只有 1 个原生 Color（Pink）占位就判定为原生 Color 商品。配置 `plugin_color_size` profile，颜色 option 用 `input[name="properties[Color]"]`，Size 用 `input[name="properties[Size]"]`，均走 `associated_label`。
- P3 原生 Size 的 radio `form` 指向 variant picker form，不在 ATC form 内；在 `native_color_size` profile 中配置 `purchase_scope_selector: div.product__section-content`。
- Full 最终覆盖 3 种模型：P1 `color_variant_size_plugin`、P2 `color_size_plugin`、P3 `color_size_variant`。P2 是本次调研后期补入的样本（SKU `GRA0B1180138`），已通过双端 Direct/Cart 校验。

## 7. 风险与待确认

### 7.1 超时/慢是否会影响真实用户

需要区分“自动化框架的失败分类”和“真实用户能感知的慢”：

| 现象 | 真实用户会遇到吗 | 说明 |
| --- | --- | --- |
| `REQUEST_TRANSPORT_FAILED` / `READINESS_TIMEOUT` / `REDIRECT_*` | 不会以这些错误出现 | 这些是 signed single-hop `route.fetch`、Request Boundary 和 15/30s readiness 预算产生的自动化错误分类；真实浏览器不经过该边界。 |
| PDP 首次加载/控件 hydration 慢 | 完整页面加载会，弱网/移动端更明显 | 本地冷启动、无缓存实测：Desktop Chromium DCL ≈2.0s，Size/ATC 控件约 2.1s 可用，但 load ≈11.1s，639 个资源/约 10.4MB；Mobile WebKit DCL ≈4.5s，Size/ATC 约 4.6s 可用，load ≈11.1s，365 个资源/约 3.4MB；Fast 3G 模拟 DCL ≈8.8s、load ≈31.9s。变体控件本身不慢，主要慢在完整 load、图片和第三方脚本。 |
| EcomSend 10% 优惠弹窗 | 会 | 约 6.6s 出现的营销弹窗，用户需要手动点 `No, thanks` 关闭；这是站点设计行为，不是测试框架独有。 |
| 购物车数量快速连点 | 可能会 | 主题在数量变化后异步刷新 `data-item-key`；用户在上一次刷新完成前快速点 `-`，可能出现输入框数值变了但后端没有收到 `/cart/change.js`。测试侧的 key 同步只修复自动化，不修复主题本身；建议向站点/主题方反馈。 |
| Cloudflare JSD / Shop 登录 iframe | 正常使用不会感知 | JSD 是 Cloudflare 的被动探测脚本；Shop iframe 是正常第三方登录组件，本地没有出现挑战页。 |
| Cloudflare 托管挑战 | 有可能，取决于出口/风控评分 | 本次本地 signed/unsigned 浏览器均未遇到；如果 Jenkins 出口或异常网络被 Cloudflare 判定为 bot，真实用户也可能看到 `Just a moment...`，需要站点侧处理。 |

结论：**我们遇到的 `REQUEST_TRANSPORT_FAILED`、readiness 超时和重定向错误主要是自动化传输/边界造成的，不会以同样形式出现在真实用户面前；但站点本身页面很重，弱网用户确实可能感到慢，购物车快速连点也存在真实主题竞态。** 30s readiness 是测试容忍度，不代表用户会等 30s，也不应替代真实性能优化。

| 项 | 需要确认 / 风险 |
| --- | --- |
| Jenkins / CI 接入 | 已完成：PR #45 加入 `run_smoke_ci.py`、Jenkinsfile 和 Jenkins 任务；PR #45/#46 合并后两个任务跟踪 `*/main` 并启用，main 上 Readonly #5 22/22、Full #3 44/44 通过。 |
| Cloudflare 出口 | 本地 signed 访问通过；Jenkins/CI 出口需实测，若出现 challenge 再按站点策略处理。 |
| 凭证过期 | `expires=2027-02-01T07:18:09Z`；到期前更新 `GRACINS_US_SHOPIFY_*`。 |
| Cloudflare JSD 规则 | 当前只放行固定的 JSD main.js → 版本化路径；Cloudflare 改路径/版本格式时需复核。 |
| document 45s 超时 | 提高 CI 单请求容忍时间；若 Jenkins 出口更慢，可能需要继续评估，但不应无限放大。 |
| PDP readiness 30s | Gracins 站点级 `pages.product.readiness_timeout_ms: 30000`；慢出口下 P1/P2 初次 hydration 可能占用 15–25s。若 CI 仍然慢，需要进一步优化 signed asset 传输，而不是无限加大超时。 |
| Home 弹窗 | EcomSend 可能改 class/按钮结构；selector 失效时 Home/Search/Browse 会被拦截。 |
| Mobile 抽屉焦点 | Jenkins Readonly #3 曾复现 `Search input not focusable`：EcomSend 弹窗抢焦点，关闭按钮的真实指针点击又触发抽屉 light-dismiss。PR #46 改为元素级 DOM click，并在焦点校验前关闭弹窗、短暂重试；main Readonly #5 / Full #3 通过，仍纳入稳定性观察。 |
| 数量 key 同步 | 当前等待最多 10s；若主题改为不更新 `data-item-key`，会退化为 `NOT_APPLICABLE`，需要重新确认。测试侧同步不修复真实用户快速连点的主题竞态。 |
| 页面重量 / 弱网 | 本地冷启动 Desktop 约 10.4MB/639 资源、Mobile 约 3.4MB/365 资源；Fast 3G 模拟 load ≈32s。真实弱网/低端设备用户可能明显感到慢，建议站点侧做性能预算、图片/第三方脚本优化。 |
| 自动折扣 | 购物车自动折扣会变化（`$25 Off on $189+` / `$50 Off on $349+`）；价格断言按 discounted unit/final 处理，不应改回硬编码。 |
| 主题漂移 | Mr Parker 升级可能改变 `.gm-menu`、`.swatches__container`、`.shopify-color-selector`、`.ajax-cart__*`、`#custom-size-form` 等；升级后复跑 Readonly/Full。 |
| 商品样本 | P1/P2/P3 与 Search/Browse 样本为当前在售商品；下架或改 handle 后需要替换。 |
| P2 商品结构 | P2 依赖单原生 Color 占位 + `.shopify-color-selector[data-color-type="fabric"]`；若该商品改回纯原生 Color 或调整 data-color-type，需要重新确认模型。 |
| 筛选 / 排序 | 页面未发现可用控件；当前 smoke 不覆盖。 |
| Checkout express | 观察到 `#express-checkout-heading`，但当前不点击快捷支付；仅做可选观察。 |

## 8. 结论

GRACINS 是 Shopify + Mr Parker 12.0.1 站点，页面结构与现有配置化页面对象兼容。最终配置下：

- Readonly both：**22/22 PASS**；
- Full both：**44/44 PASS**，0 unexpected / high-risk mutation；
- Full desktop 22/22 PASS；
- Full 覆盖 3 种商品模型：P1 `color_variant_size_plugin`（属性 Size），P2 `color_size_plugin`（属性 Color+Size，SKU `GRA0B1180138`），P3 `color_size_variant`（原生 Color+Size）；
- Checkout 可进入并完成核心区块、Order summary、价格/数量/颜色/尺码一致性校验；
- 兼容修改已覆盖 EcomSend 弹窗、Cloudflare JSD、Shop 登录 iframe、document 超时、购物车数量 key 同步和隐藏残留行。

## 9. CI 接入状态

1. **代码与配置**：PR **#45** 已合并（`4f889a7`）；搜索弹窗焦点修复 PR **#46** 已合并（`ed390f2`）。
   - `scripts/run_smoke_ci.py` 的 `SITES` 已加入 `gracins`，Full 启用 `--traffic-inventory`；
   - 已新增 `Jenkinsfile.readonly.gracins` / `Jenkinsfile.full.gracins`；
   - `ci/smoke_pipeline.groovy` 已接受 `gracins`；
   - README / `docs/smoke-ci.md` / CI 测试已更新。
2. **Jenkins 凭据**：`GRACINS_US_SHOPIFY_SIGNATURE`、`GRACINS_US_SHOPIFY_SIGNATURE_INPUT`、`GRACINS_US_SHOPIFY_SIGNATURE_AGENT` 已存在。
3. **Jenkins 任务（跟踪 `*/main`，保持启用）**：
   - `Gracins - Website Smoke - Full`：`Jenkinsfile.full.gracins`，`H 21 * * *`，`SMOKE_VIEWPORT` 可选 both/desktop/mobile；
   - `Gracins - Website Smoke - Readonly`：`Jenkinsfile.readonly.gracins`，`H 4-23/4 * * *`，`SMOKE_VIEWPORT` 可选 both/desktop/mobile；
   - feature branch 首跑：Readonly **#1 SUCCESS（22/22）**，Full **#1 SUCCESS（44/44，mutation PASS）**；
   - main 首跑：Readonly **#2 SUCCESS（22/22）**，Full **#2 SUCCESS（44/44）**；
   - PR #46 修复后：Readonly **#5 SUCCESS（22/22）**，Full **#3 SUCCESS（44/44）**，publication ACKNOWLEDGED；
   - Framework CI：PR #45、PR #46 的 branch 与 PR-merge 均 PASS。
4. **后续**：
   - 观察 `*/main` 上的 Readonly/Full 定时运行，重点确认 Jenkins 出口的 Cloudflare JSD 行为、Mobile Search 焦点、数量 key 同步和慢出口 readiness；
   - 按项目稳定性规则保留完整 Readonly/both 和连续 Full/both 基线。

## 附录：站点配置

已验证配置见 [configs/sites/gracins.yaml](../configs/sites/gracins.yaml)。

本地校验命令：

```powershell
python scripts/validate_site_config.py --site gracins
python scripts/validate_site_access.py --site gracins --viewport both
python scripts/run_website_smoke_readonly_v1.py --site gracins --viewport both
python scripts/run_website_smoke_v1.py --site gracins --viewport both
```
