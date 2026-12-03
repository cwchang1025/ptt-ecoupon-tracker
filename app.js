(function () {
  const initialData =
    window.LIVE_DATA &&
    Array.isArray(window.LIVE_DATA.LISTINGS) &&
    window.LIVE_DATA.LISTINGS.length > 0
      ? window.LIVE_DATA
      : window.MOCK_DATA;

  let STANDARD_PRODUCTS = initialData.STANDARD_PRODUCTS || {};
  let POSTS = initialData.POSTS || {};
  let LISTINGS = initialData.LISTINGS || [];
  let AFFILIATE_DEALS = initialData.AFFILIATE_DEALS || [];
  let LAST_SYNC_TEXT = initialData.LAST_SYNC_TEXT || "模擬資料";
  let GENERATED_AT = initialData.GENERATED_AT || null;
  let LATEST_POST_AT = initialData.LATEST_POST_AT || null;

  function pickDefaultHeroProductId() {
    if (STANDARD_PRODUCTS["fm-milk-936"]) return "fm-milk-936";
    const keys = Object.keys(STANDARD_PRODUCTS);
    return keys.length > 0 ? keys[0] : null;
  }

  const state = {
    search: "",
    category: "全部",
    onlyAvailable: true,
    onlyBelowAvg: false,
    sort: "newest",
    view: "list",
    heroProductId: pickDefaultHeroProductId(),
    heroDays: 14,
    heroCollapsed: false,
    modalProductId: null,
    modalDays: 14,
  };

  const CATEGORIES = [
    "全部",
    "全家",
    "7-11",
    "麥當勞",
    "星巴克",
    "點數/即享券",
    "電影/娛樂",
    "餐飲",
    "其他",
  ];

  // 快取商品歷史統計與 7 日比價資訊，避免排序與重繪重複計算
  const statsCache = new Map();
  const dealCache = new Map();
  let activeChartDismissHandlers = [];
  let lastFocusedElement = null;

  // ---------- 格式化與統計工具 ----------

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function isRateProduct(product) {
    return Boolean(product && (product.higherIsBetter || product.priceType === "rate"));
  }

  function formatRateNum(val) {
    const rounded = Number(Number(val).toFixed(1));
    return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
  }

  // 若載入到舊版 per1k 的全家點數資料（尚未等到下一次排程同步），前端即時換算為 1:XXX 匯率
  function normalizeRateProductsInPlace() {
    const fm = STANDARD_PRODUCTS["fm-points"];
    if (fm && fm.priceType === "per1k") {
      const toRate = (v) => (v && v > 0 ? Number((1000 / v).toFixed(1)) : null);
      fm.name = "全家 Fa 點（點數匯率 1:XXX，越高越划算）";
      fm.shortName = "全家點數（匯率）";
      fm.priceType = "rate";
      fm.higherIsBetter = true;
      fm.unit = "點/元";
      fm.pricePrefix = "1:";
      fm.priceSuffix = "";
      fm.decimals = 1;
      fm.dealThreshold = 2.0;
      fm.history = (fm.history || [])
        .map((d) => {
          const rMax = toRate(d.min);
          const rMin = toRate(d.max);
          const rAvg = toRate(d.avg);
          if (rMax == null || rMin == null || rAvg == null) return null;
          return { ...d, min: rMin, avg: rAvg, max: rMax, median: rAvg };
        })
        .filter(Boolean);
    }

    LISTINGS.forEach((item) => {
      if (
        item.standardProductId === "fm-points" &&
        item.priceType === "per1k" &&
        item.currency !== "P_COIN" &&
        item.currency !== "OP_POINT" &&
        item.unitPriceValue > 0
      ) {
        const rateVal = Number((1000 / item.unitPriceValue).toFixed(1));
        item.priceType = "rate";
        item.price = rateVal;
        item.unitPriceValue = rateVal;
        item.priceDisplay = `1:${formatRateNum(rateVal)}`;
      }
    });
  }

  function getLiveMinutesAgo(isoStr, fallbackMins, snapshotAgeMins = 0) {
    if (isoStr) {
      const ts = Date.parse(isoStr);
      if (!Number.isNaN(ts)) {
        return Math.max(1, Math.floor((Date.now() - ts) / 60000));
      }
    }
    const base = Number.isFinite(fallbackMins) ? fallbackMins : 0;
    return Math.max(1, Math.round(base + snapshotAgeMins));
  }

  function refreshLiveRelativeTimes() {
    let snapshotAgeMins = 0;
    if (GENERATED_AT) {
      const genTs = Date.parse(GENERATED_AT);
      if (!Number.isNaN(genTs)) {
        snapshotAgeMins = Math.max(0, Math.floor((Date.now() - genTs) / 60000));
      }
    }

    LISTINGS.forEach((item) => {
      item.postedMinutesAgo = getLiveMinutesAgo(item.postedAt, item.postedMinutesAgo, snapshotAgeMins);
    });

    Object.values(POSTS).forEach((post) => {
      post.postedMinutesAgo = getLiveMinutesAgo(post.postedAt, post.postedMinutesAgo, snapshotAgeMins);
      post.lastEditedMinutesAgo = getLiveMinutesAgo(
        post.lastEditedAt,
        post.lastEditedMinutesAgo,
        snapshotAgeMins
      );
    });
  }

  normalizeRateProductsInPlace();
  refreshLiveRelativeTimes();

  function roundByDecimals(val, decimals) {
    if (decimals <= 0) return Math.round(val);
    return Number(val.toFixed(decimals));
  }

  function formatProductPrice(product, value) {
    if (value == null || Number.isNaN(value)) return "—";
    if (isRateProduct(product)) {
      return `1:${formatRateNum(value)}`;
    }
    const numStr =
      product.decimals > 0 ? Number(value).toFixed(product.decimals) : Math.round(value);
    return `${product.pricePrefix || ""}${numStr}${product.priceSuffix || ""}`;
  }

  function formatMinutesAgo(mins) {
    if (mins < 60) return `${mins} 分鐘前`;
    if (mins >= 1440) {
      const days = Math.floor(mins / 1440);
      return `${days} 天前`;
    }
    const hours = Math.floor(mins / 60);
    const rem = mins % 60;
    return rem > 0 ? `${hours} 小時 ${rem} 分前` : `${hours} 小時前`;
  }

  function renderBoardStatusBanner() {
    const banner = document.getElementById("board-status-banner");
    const textEl = document.getElementById("board-status-text");
    const liveDot = document.querySelector(".status-pill .live-dot");
    if (!banner || !textEl) return;

    let newestAgeMins = null;
    if (LATEST_POST_AT) {
      const ts = Date.parse(LATEST_POST_AT);
      if (!Number.isNaN(ts)) {
        newestAgeMins = Math.max(0, Math.floor((Date.now() - ts) / 60000));
      }
    }
    if (newestAgeMins === null && LISTINGS.length > 0) {
      newestAgeMins = Math.min(...LISTINGS.map((x) => x.postedMinutesAgo || 0));
    }

    // 若最新交易文已超過 12 小時未更新（例如看板唯讀中），自動顯示溫和提醒
    const isQuiet = newestAgeMins !== null && newestAgeMins >= 720;
    if (liveDot) {
      liveDot.classList.toggle("is-quiet", isQuiet);
    }

    if (isQuiet) {
      const ageLabel =
        newestAgeMins >= 1440
          ? `約 ${Math.floor(newestAgeMins / 1440)} 天`
          : `約 ${Math.floor(newestAgeMins / 60)} 小時`;
      textEl.textContent = `目前 PTT e-coupon 看板暫時唯讀或無新交易文（最新交易文距今 ${ageLabel}）。下方仍保留最近一期歷史行情曲線與最後同步庫存供比價參考，待看板恢復發文後將自動恢復即時同步。`;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  function getHistorySlice(product, days) {
    return product.history.slice(-days);
  }

  function computeProductStats(productId, days) {
    const cacheKey = `${productId}:${days}`;
    if (statsCache.has(cacheKey)) return statsCache.get(cacheKey);

    const product = STANDARD_PRODUCTS[productId];
    if (!product) return null;

    const slice = getHistorySlice(product, days);
    let minVal = Infinity;
    let maxVal = -Infinity;
    let weightedAvgSum = 0;
    let totalSamples = 0;

    slice.forEach((d) => {
      if (d.min < minVal) minVal = d.min;
      if (d.max > maxVal) maxVal = d.max;
      weightedAvgSum += d.avg * d.count;
      totalSamples += d.count;
    });

    const avgRaw = totalSamples > 0 ? weightedAvgSum / totalSamples : 0;
    const avgVal = roundByDecimals(avgRaw, product.decimals);

    const liveOffers = LISTINGS.filter(
      (item) => item.standardProductId === productId && item.status === "available"
    );

    const higherBetter = isRateProduct(product);
    let bestOffer = null;
    if (liveOffers.length > 0) {
      bestOffer = liveOffers.reduce(
        (best, cur) =>
          higherBetter
            ? cur.unitPriceValue > best.unitPriceValue
              ? cur
              : best
            : cur.unitPriceValue < best.unitPriceValue
            ? cur
            : best,
        liveOffers[0]
      );
    }

    const result = {
      product,
      slice,
      min: minVal,
      max: maxVal,
      avg: avgVal,
      totalSamples,
      liveOffers,
      bestOffer,
    };
    statsCache.set(cacheKey, result);
    return result;
  }

  // 計算單一商品與近 7 天加權均價的差異（一般品項越低越划算；匯率品項 1:XXX 越高越划算）
  function getDealInfo(item) {
    if (!item.standardProductId) return null;
    if (dealCache.has(item.id)) return dealCache.get(item.id);

    const stats7 = computeProductStats(item.standardProductId, 7);
    if (!stats7) return null;

    const product = stats7.product;
    const higherBetter = isRateProduct(product);
    const rawDiff = higherBetter
      ? item.unitPriceValue - stats7.avg
      : stats7.avg - item.unitPriceValue;
    const roundedDiff = roundByDecimals(rawDiff, product.decimals);
    const threshold = product.dealThreshold ?? (product.decimals > 0 ? 0.5 : 1);

    const isAvailable = item.status === "available";
    const isGoodDeal = isAvailable && roundedDiff >= threshold;
    const isWorseThanAvg = roundedDiff <= -threshold;

    const absStr = higherBetter
      ? formatRateNum(Math.abs(roundedDiff))
      : product.decimals > 0
      ? Math.abs(roundedDiff).toFixed(product.decimals)
      : String(Math.round(Math.abs(roundedDiff)));

    let label = "符合均價";
    if (higherBetter) {
      if (roundedDiff >= threshold) label = `優於均價 +${absStr}點`;
      else if (isWorseThanAvg) label = `差於均價 -${absStr}點`;
    } else if (product.priceType === "discount") {
      if (roundedDiff >= threshold) label = `低於均價 -${absStr}折`;
      else if (isWorseThanAvg) label = `高於均價 +${absStr}折`;
    } else if (product.priceType === "per1k") {
      if (roundedDiff >= threshold) label = `低於均價 -$${absStr}/千點`;
      else if (isWorseThanAvg) label = `高於均價 +$${absStr}/千點`;
    } else {
      if (roundedDiff >= threshold) label = `低於均價 -$${absStr}`;
      else if (isWorseThanAvg) label = `高於均價 +$${absStr}`;
    }

    const info = {
      avg7: stats7.avg,
      avg7Display: formatProductPrice(product, stats7.avg),
      diff: roundedDiff,
      isGoodDeal,
      isAboveAvg: isWorseThanAvg,
      label,
      dealRatio: stats7.avg > 0 ? roundedDiff / stats7.avg : 0,
    };
    dealCache.set(item.id, info);
    return info;
  }

  function getPostItemsCount(postId) {
    return LISTINGS.filter((x) => x.postId === postId).length;
  }

  function getPriceGroupOrder(item) {
    if (item.priceType === "cash") return 0;
    if (item.priceType === "rate") return 1;
    if (item.priceType === "per1k") return 2;
    if (item.priceType === "discount") return 3;
    return 4;
  }

  // ---------- 互動式 SVG 價格曲線圖（最高 / 平均 / 最低） ----------

  function registerOutsideTouchDismiss(container, hideFn) {
    const handler = (e) => {
      if (!container.contains(e.target)) {
        hideFn();
      }
    };
    document.addEventListener("touchstart", handler, { passive: true });
    activeChartDismissHandlers.push({ container, handler });
  }

  function cleanupChartDismissFor(container) {
    activeChartDismissHandlers = activeChartDismissHandlers.filter((entry) => {
      if (entry.container === container) {
        document.removeEventListener("touchstart", entry.handler);
        return false;
      }
      return true;
    });
  }

  function renderPriceChart(container, productId, days, options = {}) {
    cleanupChartDismissFor(container);

    const stats = computeProductStats(productId, days);
    if (!stats) {
      container.innerHTML = `<div class="empty-state">尚無歷史行情資料</div>`;
      return;
    }

    const { product, slice } = stats;
    const higherBetter = isRateProduct(product);
    const width = options.width || Math.max(260, Math.round(container.clientWidth || 680));
    const height = options.height || Math.max(145, Math.round(container.clientHeight || 175));
    const isNarrow = width < 460;
    const isLongPrice = (product.priceSuffix || "").length >= 2 || higherBetter;
    const pad = isNarrow
      ? { top: 14, right: 10, bottom: 26, left: isLongPrice ? 58 : 42 }
      : { top: 12, right: 16, bottom: 24, left: isLongPrice ? 66 : 50 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    const rawMin = Math.min(...slice.map((d) => d.min));
    const rawMax = Math.max(...slice.map((d) => d.max));
    const minSpan = higherBetter ? 6 : product.decimals >= 2 ? 0.2 : product.decimals === 1 ? 1 : 4;
    const span = Math.max(rawMax - rawMin, minSpan);
    const yMin = rawMin - span * 0.14;
    const yMax = rawMax + span * 0.14;

    const xAt = (idx) =>
      slice.length === 1 ? pad.left + plotW / 2 : pad.left + (idx / (slice.length - 1)) * plotW;
    const yAt = (val) => pad.top + ((yMax - val) / (yMax - yMin)) * plotH;

    // 水平格線（3 條，精簡清爽）
    const gridSteps = 3;
    let gridSvg = "";
    for (let i = 0; i <= gridSteps; i++) {
      const ratio = i / gridSteps;
      const val = yMax - ratio * (yMax - yMin);
      const y = pad.top + ratio * plotH;
      gridSvg += `
        <line class="chart-grid-line" x1="${pad.left}" y1="${y.toFixed(1)}" x2="${width - pad.right}" y2="${y.toFixed(1)}" />
        <text class="chart-axis-text" x="${pad.left - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end">${escapeHtml(
          formatProductPrice(product, val)
        )}</text>
      `;
    }

    // X 軸日期標籤（依螢幕寬度自動避免重疊）
    const tickInterval = isNarrow
      ? slice.length <= 7
        ? 2
        : slice.length <= 14
        ? 4
        : 9
      : slice.length <= 7
      ? 1
      : slice.length <= 14
      ? 2
      : 5;
    let xAxisSvg = "";
    slice.forEach((d, idx) => {
      const isLast = idx === slice.length - 1;
      const isNearLast = isNarrow && !isLast && slice.length - 1 - idx < Math.ceil(tickInterval * 0.6);
      if (idx === 0 || isLast || (!isNearLast && idx % tickInterval === 0)) {
        const x = xAt(idx);
        const anchor = idx === 0 ? "start" : isLast ? "end" : "middle";
        xAxisSvg += `<text class="chart-axis-text" x="${x.toFixed(1)}" y="${height - 6}" text-anchor="${anchor}">${d.date}</text>`;
      }
    });

    const maxPts = slice.map((d, i) => `${xAt(i).toFixed(1)},${yAt(d.max).toFixed(1)}`);
    const avgPts = slice.map((d, i) => `${xAt(i).toFixed(1)},${yAt(d.avg).toFixed(1)}`);
    const minPts = slice.map((d, i) => `${xAt(i).toFixed(1)},${yAt(d.min).toFixed(1)}`);
    const bandPath = `M ${maxPts.join(" L ")} L ${minPts.slice().reverse().join(" L ")} Z`;

    // 匯率型（1:XXX）越高越划算：上方高點線畫綠色、下方低點線畫紅色
    const topLineClass = higherBetter ? "chart-line-min" : "chart-line-max";
    const botLineClass = higherBetter ? "chart-line-max" : "chart-line-min";
    const topDotColor = higherBetter ? "var(--min-color)" : "var(--max-color)";
    const botDotColor = higherBetter ? "var(--max-color)" : "var(--min-color)";

    container.innerHTML = `
      <svg class="price-chart-svg" viewBox="0 0 ${width} ${height}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="${escapeHtml(
        product.shortName
      )} 近 ${days} 天歷史行情曲線">
        ${gridSvg}
        ${xAxisSvg}
        <path class="chart-band-path" d="${bandPath}" />
        <polyline class="${topLineClass}" points="${maxPts.join(" ")}" />
        <polyline class="${botLineClass}" points="${minPts.join(" ")}" />
        <polyline class="chart-line-avg" points="${avgPts.join(" ")}" />

        <line class="chart-crosshair" x1="0" y1="${pad.top}" x2="0" y2="${pad.top + plotH}" />
        <circle class="hover-dot-max" r="4.5" fill="${topDotColor}" stroke="var(--surface)" stroke-width="2" style="opacity:0; pointer-events:none;" />
        <circle class="hover-dot-avg" r="5" fill="var(--avg-color)" stroke="var(--surface)" stroke-width="2" style="opacity:0; pointer-events:none;" />
        <circle class="hover-dot-min" r="4.5" fill="${botDotColor}" stroke="var(--surface)" stroke-width="2" style="opacity:0; pointer-events:none;" />

        <rect class="chart-hit-area" x="${pad.left}" y="${pad.top}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor: crosshair;" />
      </svg>
      <div class="chart-tooltip"></div>
    `;

    const svg = container.querySelector("svg");
    const hitArea = container.querySelector(".chart-hit-area");
    const crosshair = container.querySelector(".chart-crosshair");
    const dotMax = container.querySelector(".hover-dot-max");
    const dotAvg = container.querySelector(".hover-dot-avg");
    const dotMin = container.querySelector(".hover-dot-min");
    const tooltip = container.querySelector(".chart-tooltip");
    let touchHideTimer = null;

    function updateHover(clientX) {
      clearTimeout(touchHideTimer);
      const rect = svg.getBoundingClientRect();
      const relX = ((clientX - rect.left) / rect.width) * width;
      const clamped = Math.max(pad.left, Math.min(width - pad.right, relX));
      const ratio = (clamped - pad.left) / plotW;
      const idx = Math.max(0, Math.min(slice.length - 1, Math.round(ratio * (slice.length - 1))));
      const d = slice[idx];
      const cx = xAt(idx);

      crosshair.setAttribute("x1", cx.toFixed(1));
      crosshair.setAttribute("x2", cx.toFixed(1));
      crosshair.style.opacity = "1";

      dotMax.setAttribute("cx", cx.toFixed(1));
      dotMax.setAttribute("cy", yAt(d.max).toFixed(1));
      dotMax.style.opacity = "1";

      dotAvg.setAttribute("cx", cx.toFixed(1));
      dotAvg.setAttribute("cy", yAt(d.avg).toFixed(1));
      dotAvg.style.opacity = "1";

      dotMin.setAttribute("cx", cx.toFixed(1));
      dotMin.setAttribute("cy", yAt(d.min).toFixed(1));
      dotMin.style.opacity = "1";

      tooltip.innerHTML = `
        <div class="tooltip-date">
          <span>${d.fullDate}</span>
          <span class="muted-small">${d.count} 筆樣本</span>
        </div>
        <div class="tooltip-row">
          <span style="color: ${topDotColor};">● ${higherBetter ? "最高匯率（最划算）" : "最高價"}</span>
          <strong>${escapeHtml(formatProductPrice(product, d.max))}</strong>
        </div>
        <div class="tooltip-row">
          <span style="color: var(--avg-color);">● ${higherBetter ? "平均匯率" : "平均價"}</span>
          <strong>${escapeHtml(formatProductPrice(product, d.avg))}</strong>
        </div>
        <div class="tooltip-row">
          <span style="color: ${botDotColor};">● ${higherBetter ? "最低匯率" : "最低價"}</span>
          <strong>${escapeHtml(formatProductPrice(product, d.min))}</strong>
        </div>
      `;

      tooltip.classList.add("visible");

      const containerRect = container.getBoundingClientRect();
      const pxX = (cx / width) * containerRect.width;
      const tipW = tooltip.offsetWidth || 168;
      const leftPos = pxX + tipW + 20 > containerRect.width ? pxX - tipW - 14 : pxX + 14;
      tooltip.style.left = `${Math.max(6, leftPos)}px`;
    }

    function hideHover() {
      clearTimeout(touchHideTimer);
      crosshair.style.opacity = "0";
      dotMax.style.opacity = "0";
      dotAvg.style.opacity = "0";
      dotMin.style.opacity = "0";
      tooltip.classList.remove("visible");
    }

    hitArea.addEventListener("mousemove", (e) => updateHover(e.clientX));
    hitArea.addEventListener("mouseleave", hideHover);
    hitArea.addEventListener(
      "touchstart",
      (e) => {
        if (e.touches[0]) updateHover(e.touches[0].clientX);
      },
      { passive: true }
    );
    hitArea.addEventListener(
      "touchmove",
      (e) => {
        if (e.touches[0]) updateHover(e.touches[0].clientX);
      },
      { passive: true }
    );
    hitArea.addEventListener(
      "touchend",
      () => {
        // 放開手指後短暫保留方便讀數，接著自動收起（點擊外部也會立即收起）
        clearTimeout(touchHideTimer);
        touchHideTimer = setTimeout(hideHover, 2200);
      },
      { passive: true }
    );

    registerOutsideTouchDismiss(container, hideHover);
  }

  // ---------- 渲染頂部熱門價格曲線總覽 ----------

  function renderKpiCards(container, stats, days) {
    const { product, min, avg, max, totalSamples, liveOffers, bestOffer } = stats;
    const higherBetter = isRateProduct(product);
    const hasCashRetail = product.priceType === "cash" && product.retailPrice != null;

    const bestVal = higherBetter ? max : min;
    const worstVal = higherBetter ? min : max;

    const bestLabelFull = higherBetter ? `近 ${days} 天最高匯率` : `近 ${days} 天最低價`;
    const bestLabelShort = higherBetter ? `${days}天最高` : `${days}天最低`;
    const bestFullSub = higherBetter ? "區間內最划算匯率" : "區間內出現的最低報價";
    const bestShortSub = hasCashRetail
      ? `約 ${Math.round((min / product.retailPrice) * 100)} 折`
      : higherBetter
      ? "最划算"
      : "區間低點";

    const avgLabelFull = higherBetter ? `近 ${days} 天平均匯率` : `近 ${days} 天加權均價`;
    const avgLabelShort = higherBetter ? `${days}天均率` : `${days}天均價`;

    const worstLabelFull = higherBetter ? `近 ${days} 天最低匯率` : `近 ${days} 天最高價`;
    const worstLabelShort = higherBetter ? `${days}天最低` : `${days}天最高`;
    const worstFullSub = hasCashRetail
      ? `原價參考 $${product.retailPrice}`
      : higherBetter
      ? "區間內最低掛單匯率"
      : "區間內最高掛單價";
    const worstShortSub = hasCashRetail
      ? `原價 $${product.retailPrice}`
      : higherBetter
      ? "區間低點"
      : "區間高點";

    const liveLabelFull = higherBetter ? "目前架上最高匯率" : "目前架上最低價";
    const liveLabelShort = higherBetter ? "架上最高" : "架上最低";

    container.innerHTML = `
      <div class="kpi-card kpi-min">
        <div class="kpi-label">
          <span class="kpi-label-full">${bestLabelFull}</span>
          <span class="kpi-label-short">${bestLabelShort}</span>
        </div>
        <div class="kpi-value num">${escapeHtml(formatProductPrice(product, bestVal))}</div>
        <div class="kpi-sub">
          <span class="kpi-sub-full">${bestFullSub}</span>
          <span class="kpi-sub-short num">${bestShortSub}</span>
        </div>
      </div>
      <div class="kpi-card kpi-avg">
        <div class="kpi-label">
          <span class="kpi-label-full">${avgLabelFull}</span>
          <span class="kpi-label-short">${avgLabelShort}</span>
        </div>
        <div class="kpi-value num">${escapeHtml(formatProductPrice(product, avg))}</div>
        <div class="kpi-sub">
          <span class="kpi-sub-full">依 ${totalSamples} 筆樣本加權計算</span>
          <span class="kpi-sub-short num">${totalSamples} 筆樣本</span>
        </div>
      </div>
      <div class="kpi-card kpi-max">
        <div class="kpi-label">
          <span class="kpi-label-full">${worstLabelFull}</span>
          <span class="kpi-label-short">${worstLabelShort}</span>
        </div>
        <div class="kpi-value num">${escapeHtml(formatProductPrice(product, worstVal))}</div>
        <div class="kpi-sub">
          <span class="kpi-sub-full">${worstFullSub}</span>
          <span class="kpi-sub-short num">${worstShortSub}</span>
        </div>
      </div>
      <div class="kpi-card kpi-live">
        <div class="kpi-label">
          <span class="kpi-label-full">${liveLabelFull}</span>
          <span class="kpi-label-short">${liveLabelShort}</span>
        </div>
        <div class="kpi-value num">${
          bestOffer ? escapeHtml(bestOffer.priceDisplay) : "無貨"
        }</div>
        <div class="kpi-sub">
          <span class="kpi-sub-full">目前有 ${liveOffers.length} 筆販售中</span>
          <span class="kpi-sub-short num">${liveOffers.length} 筆有貨</span>
        </div>
      </div>
    `;
  }

  function updateChartLegend(legendEl, higherBetter) {
    if (!legendEl) return;
    if (higherBetter) {
      legendEl.innerHTML = `
        <span class="legend-item"><i class="swatch swatch-min"></i>最高匯率</span>
        <span class="legend-item"><i class="swatch swatch-avg"></i>平均匯率</span>
        <span class="legend-item"><i class="swatch swatch-max"></i>最低匯率</span>
        <span class="legend-item"><i class="swatch swatch-band"></i>匯率區間</span>
      `;
    } else {
      legendEl.innerHTML = `
        <span class="legend-item"><i class="swatch swatch-max"></i>最高價</span>
        <span class="legend-item"><i class="swatch swatch-avg"></i>平均價</span>
        <span class="legend-item"><i class="swatch swatch-min"></i>最低價</span>
        <span class="legend-item"><i class="swatch swatch-band"></i>價格區間</span>
      `;
    }
  }

  function renderHeroTrend() {
    const pillsEl = document.getElementById("hero-product-pills");
    const selectEl = document.getElementById("hero-product-select");
    const titleEl = document.getElementById("hero-chart-title");
    const kpiEl = document.getElementById("hero-kpi-grid");
    const chartEl = document.getElementById("hero-chart-container");

    const products = Object.values(STANDARD_PRODUCTS);
    pillsEl.innerHTML = products
      .map(
        (p) => `
        <button type="button" class="pill-btn ${p.id === state.heroProductId ? "active" : ""}" data-product-id="${p.id}">
          ${escapeHtml(p.shortName)}
        </button>
      `
      )
      .join("");

    pillsEl.querySelectorAll(".pill-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.heroProductId = btn.dataset.productId;
        renderHeroTrend();
      });
    });

    if (selectEl) {
      selectEl.innerHTML = products
        .map(
          (p) =>
            `<option value="${p.id}" ${p.id === state.heroProductId ? "selected" : ""}>[${escapeHtml(
              p.brand
            )}] ${escapeHtml(p.shortName)}</option>`
        )
        .join("");
      selectEl.value = state.heroProductId;
    }

    const stats = computeProductStats(state.heroProductId, state.heroDays);
    if (!stats) return;
    titleEl.textContent = stats.product.name;
    updateChartLegend(document.querySelector(".trend-hero .chart-legend"), isRateProduct(stats.product));
    renderKpiCards(kpiEl, stats, state.heroDays);
    renderPriceChart(chartEl, state.heroProductId, state.heroDays);
  }

  // ---------- 篩選、分類與商品庫存清單 ----------

  function matchesFilters(item, { ignoreCategory = false } = {}) {
    if (state.onlyAvailable && item.status !== "available") return false;
    if (!ignoreCategory && state.category !== "全部" && item.brand !== state.category) {
      return false;
    }

    if (state.onlyBelowAvg) {
      const deal = getDealInfo(item);
      if (!deal || !deal.isGoodDeal) return false;
    }

    const q = state.search.trim().toLowerCase();
    if (q) {
      const post = POSTS[item.postId];
      const std = item.standardProductId ? STANDARD_PRODUCTS[item.standardProductId] : null;
      const haystack = [
        item.title,
        item.brand,
        item.specNote,
        item.tags.join(" "),
        post ? post.author : "",
        post ? post.title : "",
        std ? std.name : "",
        std ? std.shortName : "",
        std && std.aliases ? std.aliases.join(" ") : "",
      ]
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(q)) return false;
    }

    return true;
  }

  function renderCategories() {
    const bar = document.getElementById("category-bar");
    const counts = {};
    CATEGORIES.forEach((c) => (counts[c] = 0));

    // 分類按鈕數字同步套用搜尋與篩選條件，與下方列表筆數完全對齊
    LISTINGS.forEach((item) => {
      if (!matchesFilters(item, { ignoreCategory: true })) return;
      counts["全部"] += 1;
      if (counts[item.brand] !== undefined) counts[item.brand] += 1;
    });

    bar.innerHTML = CATEGORIES.map(
      (cat) => `
      <button type="button" class="cat-btn ${state.category === cat ? "active" : ""}" data-cat="${escapeHtml(cat)}">
        <span>${escapeHtml(cat)}</span>
        <span class="cat-count">${counts[cat] || 0}</span>
      </button>
    `
    ).join("");

    bar.querySelectorAll(".cat-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.category = btn.dataset.cat;
        renderCategories();
        renderListings();
      });
    });
  }

  function getFilteredListings() {
    const items = LISTINGS.filter((item) => matchesFilters(item));

    items.sort((a, b) => {
      if (state.sort === "newest") return a.postedMinutesAgo - b.postedMinutesAgo;

      if (state.sort === "price-asc" || state.sort === "price-desc") {
        // 先按計價類型分組（現金單價優先，避免匯率、每千點、折數與現金元混排失真）
        const groupDiff = getPriceGroupOrder(a) - getPriceGroupOrder(b);
        if (groupDiff !== 0) return groupDiff;
        const isRate = a.priceType === "rate";
        if (state.sort === "price-asc") {
          return isRate ? b.unitPriceValue - a.unitPriceValue : a.unitPriceValue - b.unitPriceValue;
        }
        return isRate ? a.unitPriceValue - b.unitPriceValue : b.unitPriceValue - a.unitPriceValue;
      }

      if (state.sort === "expiry") return b.expiryDaysLeft - a.expiryDaysLeft;

      if (state.sort === "deal") {
        const aAvail = a.status === "available" ? 0 : 1;
        const bAvail = b.status === "available" ? 0 : 1;
        if (aAvail !== bAvail) return aAvail - bAvail;
        const da = getDealInfo(a)?.dealRatio ?? -999;
        const db = getDealInfo(b)?.dealRatio ?? -999;
        return db - da;
      }

      return 0;
    });

    return items;
  }

  function renderStatusBadge(status) {
    if (status === "available") return `<span class="status-badge status-available">● 販售中</span>`;
    if (status === "pending") return `<span class="status-badge status-pending">● 洽中</span>`;
    return `<span class="status-badge status-sold">● 已售出</span>`;
  }

  function renderListings() {
    const container = document.getElementById("listings-container");
    const listHeader = document.getElementById("list-header");
    const resultCount = document.getElementById("result-count");

    container.className = `listings-container view-${state.view}`;
    listHeader.classList.toggle("hidden", state.view !== "list");

    const items = getFilteredListings();
    resultCount.textContent = `顯示 ${items.length} 筆商品`;

    if (items.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <strong>找不到符合條件的上架商品</strong>
          <p>試著清除搜尋關鍵字、切換品牌分類，或取消「只看販售中／低於均價」篩選。</p>
        </div>
      `;
      return;
    }

    const htmlParts = [];
    items.forEach((item, index) => {
      const post = POSTS[item.postId];
      const deal = getDealInfo(item);
      const siblingCount = getPostItemsCount(item.postId) - 1;
      const isUrgentExpiry = item.expiryDaysLeft <= 7;

      let dealBadgeHtml;
      if (!deal) {
        dealBadgeHtml = `<span class="deal-none">冷門單筆・無均價</span>`;
      } else if (item.status !== "available") {
        // 已售出／洽中不顯示「🔥 低於均價」推薦徽章，只顯示純行情參考
        dealBadgeHtml = `<span class="deal-none">近7日均 ${escapeHtml(deal.avg7Display)}</span>`;
      } else if (deal.isGoodDeal) {
        dealBadgeHtml = `<span class="deal-badge deal-good">🔥 ${escapeHtml(deal.label)}</span>`;
      } else {
        dealBadgeHtml = `<span class="deal-badge deal-fair">${escapeHtml(deal.label)}</span>`;
      }

      const expiryDateText =
        item.expiryDate === "無期限" || item.expiryDate === "未標明"
          ? item.expiryDate
          : item.expiryDate.replace(/-/g, "/");

      const expiryHtml =
        item.expiryDate === "無期限"
          ? `<span class="expiry-label">兌換期限：</span><strong class="num">無期限</strong><span class="expiry-sub">（長期可用）</span>`
          : item.expiryDate === "未標明"
          ? `<span class="expiry-label">兌換期限：</span><span class="expiry-sub">未標明</span>`
          : isUrgentExpiry
          ? `<span class="expiry-label">兌換期限：</span><span class="expiry-urgent">⚠ ${expiryDateText} 到期（剩 ${item.expiryDaysLeft} 天）</span>`
          : `<span class="expiry-label">兌換期限：</span><strong class="num">${expiryDateText} 到期</strong><span class="expiry-sub">（剩 ${item.expiryDaysLeft} 天）</span>`;

      htmlParts.push(`
        <article class="item-row ${item.status === "sold" ? "is-sold" : ""}">
          <div class="col-status">
            ${renderStatusBadge(item.status)}
            <span class="stock-text num">${escapeHtml(item.quantityText)}</span>
          </div>

          <div class="col-info">
            <div class="item-top-meta">
              <span class="brand-tag">${escapeHtml(item.brand)}</span>
              ${item.bulkOnly ? `<span class="bulk-tag">限全收</span>` : ""}
              ${
                siblingCount > 0
                  ? `<button type="button" class="bundle-link" data-open-post="${item.postId}">同篇還有 ${siblingCount} 件 ▸</button>`
                  : ""
              }
            </div>
            <button type="button" class="item-title-btn" data-open-item="${item.id}">
              ${escapeHtml(item.title)}
            </button>
            <div class="item-spec">${escapeHtml(item.specNote)}</div>
            <div class="item-sub-meta">
              <span>賣家 <strong>${escapeHtml(post ? post.author : "—")}</strong></span>
              <span>· ${formatMinutesAgo(item.postedMinutesAgo)}</span>
              ${item.tags.map((t) => `<span class="meta-chip">${escapeHtml(t)}</span>`).join("")}
            </div>
          </div>

          <div class="col-price">
            <span class="price-main num">${escapeHtml(item.priceDisplay)}</span>
            ${dealBadgeHtml}
          </div>

          <div class="col-expiry">
            ${expiryHtml}
          </div>

          <div class="col-actions">
            <button type="button" class="btn-chart" data-open-item="${item.id}" title="${
        item.standardProductId ? "查看最高/平均/最低價格曲線與比價" : "查看貼文詳情"
      }">
              ${item.standardProductId ? "📈 行情" : "📄 詳情"}
            </button>
            <a class="btn-ptt" href="${escapeHtml(post ? post.pttUrl : "#")}" target="_blank" rel="noopener noreferrer">
              PTT 原文 ↗
            </a>
          </div>
        </article>
      `);
    });

    container.innerHTML = htmlParts.join("");

    container.querySelectorAll("[data-open-item]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = LISTINGS.find((x) => x.id === btn.dataset.openItem);
        if (!item) return;
        if (item.standardProductId) {
          openProductModal(item.standardProductId, 14);
        } else {
          openPostModal(item.postId, item.id);
        }
      });
    });

    container.querySelectorAll("[data-open-post]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openPostModal(btn.dataset.openPost);
      });
    });
  }

  // ---------- 渲染側邊欄（今日行情速覽 + 聯盟行銷） ----------

  function renderSidebar() {
    const marketEl = document.getElementById("sidebar-market-list");
    const allStdIds = Object.keys(STANDARD_PRODUCTS);
    const featuredIds = allStdIds
      .map((id) => ({ id, stats: computeProductStats(id, 7) }))
      .filter((x) => x.stats)
      .sort((a, b) => b.stats.liveOffers.length - a.stats.liveOffers.length || b.stats.totalSamples - a.stats.totalSamples)
      .slice(0, 6)
      .map((x) => x.id);

    marketEl.innerHTML =
      featuredIds.length > 0
        ? featuredIds
            .map((id) => {
              const stats = computeProductStats(id, 7);
              const p = stats.product;
              return `
                <button type="button" class="market-mini-item" data-modal-product="${p.id}">
                  <div>
                    <span class="market-mini-name">${escapeHtml(p.shortName)}</span>
                    <span class="market-mini-sub">架上 ${stats.liveOffers.length} 筆販售中</span>
                  </div>
                  <div class="market-mini-prices">
                    <span class="market-mini-avg num">均 ${escapeHtml(formatProductPrice(p, stats.avg))}</span>
                    <span class="market-mini-range num">${escapeHtml(
                      formatProductPrice(p, stats.min)
                    )} ～ ${escapeHtml(formatProductPrice(p, stats.max))}</span>
                  </div>
                </button>
              `;
            })
            .join("")
        : `<p class="muted-small">尚無累積足夠的歷史行情資料</p>`;

    marketEl.querySelectorAll("[data-modal-product]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openProductModal(btn.dataset.modalProduct, 14);
      });
    });

    const affCard = document.getElementById("sidebar-affiliate-card");
    const affEl = document.getElementById("sidebar-affiliate-list");
    const liveAffiliates = (AFFILIATE_DEALS || []).filter(
      (deal) => deal && typeof deal.url === "string" && /^https?:\/\//i.test(deal.url)
    );
    if (affCard && affEl) {
      if (liveAffiliates.length > 0) {
        affCard.classList.remove("hidden");
        affEl.innerHTML = liveAffiliates
          .map(
            (deal) => `
          <a class="affiliate-item" href="${escapeHtml(deal.url)}" target="_blank" rel="noopener noreferrer sponsored">
            <div class="affiliate-item-top">
              <span class="affiliate-partner">${escapeHtml(deal.partner)}</span>
              <span class="brand-tag">${escapeHtml(deal.badge)}</span>
            </div>
            <div class="affiliate-title">${escapeHtml(deal.title)}</div>
            <p class="affiliate-sub">${escapeHtml(deal.subtitle)}</p>
            <span class="affiliate-cta">${escapeHtml(deal.cta)} →</span>
          </a>
        `
          )
          .join("");
      } else {
        affCard.classList.add("hidden");
        affEl.innerHTML = "";
      }
    }
  }

  // ---------- 彈窗管理（背景鎖捲、焦點還原、切換區間不重建整頁） ----------

  const modalEl = document.getElementById("detail-modal");
  const modalEyebrow = document.getElementById("modal-eyebrow");
  const modalTitle = document.getElementById("modal-title");
  const modalBody = document.getElementById("modal-body");
  const modalCloseBtn = document.getElementById("modal-close");

  function showModal() {
    if (modalEl.classList.contains("hidden")) {
      lastFocusedElement = document.activeElement;
      modalEl.classList.remove("hidden");
      document.body.classList.add("modal-open");
      modalCloseBtn.focus();
    }
  }

  function closeModal() {
    const modalChartEl = document.getElementById("modal-chart-container");
    if (modalChartEl) cleanupChartDismissFor(modalChartEl);
    modalEl.classList.add("hidden");
    document.body.classList.remove("modal-open");
    state.modalProductId = null;
    if (lastFocusedElement && typeof lastFocusedElement.focus === "function" && document.contains(lastFocusedElement)) {
      lastFocusedElement.focus();
    }
    lastFocusedElement = null;
  }

  function updateModalChartRange(productId, days) {
    state.modalDays = days;
    const stats = computeProductStats(productId, days);
    if (!stats) return;

    modalBody.querySelectorAll("#modal-range-selector .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.days) === days);
    });

    const kpiEl = document.getElementById("modal-kpi-grid");
    const chartEl = document.getElementById("modal-chart-container");
    if (kpiEl) renderKpiCards(kpiEl, stats, days);
    if (chartEl) renderPriceChart(chartEl, productId, days);
  }

  function openProductModal(productId, days = 14) {
    state.modalProductId = productId;
    state.modalDays = days;

    const stats = computeProductStats(productId, days);
    if (!stats) return;
    const { product, liveOffers } = stats;

    modalEyebrow.textContent = `${product.brand}・歷史價格曲線與同款比價`;
    modalTitle.textContent = product.name;

    const higherBetter = isRateProduct(product);
    const sortedOffers = [...liveOffers].sort((a, b) =>
      higherBetter ? b.unitPriceValue - a.unitPriceValue : a.unitPriceValue - b.unitPriceValue
    );

    const offersHtml =
      sortedOffers.length > 0
        ? sortedOffers
            .map((item) => {
              const post = POSTS[item.postId];
              const expText =
                item.expiryDate === "無期限" ? "無期限" : item.expiryDate.replace(/-/g, "/");
              return `
                <div class="modal-offer-row">
                  <div>
                    <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                      <strong class="num" style="font-size:16px;">${escapeHtml(item.priceDisplay)}</strong>
                      <span class="status-badge status-available">${escapeHtml(item.quantityText)}</span>
                      ${item.bulkOnly ? `<span class="bulk-tag">限全收</span>` : ""}
                      <span class="muted-small">兌換期限：${escapeHtml(expText)}</span>
                    </div>
                    <div class="muted-small" style="margin-top:3px;">
                      賣家 <strong>${escapeHtml(post.author)}</strong> · ${formatMinutesAgo(
                item.postedMinutesAgo
              )} · ${escapeHtml(item.specNote)}
                    </div>
                  </div>
                  <div style="display:flex; gap:6px; align-items:center;">
                    <button type="button" class="btn-chart" data-switch-post="${item.postId}">同篇商品</button>
                    <a class="btn-ptt" href="${escapeHtml(post.pttUrl)}" target="_blank" rel="noopener noreferrer">PTT 原文 ↗</a>
                  </div>
                </div>
              `;
            })
            .join("")
        : `<div class="empty-state" style="padding:18px;">目前 PTT 架上暫無販售中的同款商品，系統每 30 分鐘持續追蹤更新。</div>`;

    const aff = product.affiliateFallback;
    const hasLiveAff = aff && typeof aff.url === "string" && /^https?:\/\//i.test(aff.url);
    const affiliateHtml = hasLiveAff
      ? `
      <div class="modal-affiliate-box">
        <div>
          <span class="affiliate-disclosure">合作推薦・${escapeHtml(aff.platform)}</span>
          <div style="font-weight:800; margin-top:4px;">${escapeHtml(aff.title)} ${
          aff.price ? `<span class="num" style="color:var(--accent);">$${aff.price}</span>` : ""
        }</div>
          <div class="muted-small">${escapeHtml(aff.badge)}</div>
        </div>
        <a class="btn-ptt" href="${escapeHtml(aff.url)}" target="_blank" rel="noopener noreferrer sponsored">前往查看 ↗</a>
      </div>
    `
      : "";

    modalBody.innerHTML = `
      <div class="modal-sub-header">
        <span class="muted-small">檢視時間範圍（最高 / 加權平均 / 最低價曲線）</span>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <a class="btn-chart" href="/p/${encodeURIComponent(product.id)}.html">獨立行情頁 ↗</a>
          <div class="segmented-control" id="modal-range-selector">
            <button type="button" class="seg-btn ${days === 7 ? "active" : ""}" data-days="7">近 7 天</button>
            <button type="button" class="seg-btn ${days === 14 ? "active" : ""}" data-days="14">近 14 天</button>
            <button type="button" class="seg-btn ${days === 30 ? "active" : ""}" data-days="30">近 30 天</button>
          </div>
        </div>
      </div>

      <div class="kpi-grid" id="modal-kpi-grid"></div>

      <div class="chart-card">
        <div class="chart-legend-row">
          <div class="chart-legend" id="modal-chart-legend">
            ${
              higherBetter
                ? `<span class="legend-item"><i class="swatch swatch-min"></i>最高匯率</span>
                   <span class="legend-item"><i class="swatch swatch-avg"></i>平均匯率</span>
                   <span class="legend-item"><i class="swatch swatch-max"></i>最低匯率</span>
                   <span class="legend-item"><i class="swatch swatch-band"></i>匯率區間帶</span>`
                : `<span class="legend-item"><i class="swatch swatch-max"></i>最高價</span>
                   <span class="legend-item"><i class="swatch swatch-avg"></i>平均價</span>
                   <span class="legend-item"><i class="swatch swatch-min"></i>最低價</span>
                   <span class="legend-item"><i class="swatch swatch-band"></i>價格區間帶</span>`
            }
          </div>
        </div>
        <div class="chart-stage" id="modal-chart-container"></div>
      </div>

      <div>
        <h4 style="margin:0 0 8px; font-size:15px;">目前架上同款賣家報價（${sortedOffers.length} 筆販售中）</h4>
        <div class="modal-offers-list">${offersHtml}</div>
      </div>

      ${affiliateHtml}
    `;

    showModal();
    modalBody.scrollTop = 0;

    updateModalChartRange(productId, days);

    modalBody.querySelectorAll("#modal-range-selector .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        // 就地更新 KPI 與曲線，不重建整個彈窗也不重置捲動位置
        updateModalChartRange(productId, Number(btn.dataset.days));
      });
    });

    modalBody.querySelectorAll("[data-switch-post]").forEach((btn) => {
      btn.addEventListener("click", () => openPostModal(btn.dataset.switchPost));
    });
  }

  function openPostModal(postId, highlightItemId = null) {
    state.modalProductId = null;
    const post = POSTS[postId];
    if (!post) return;
    const postItems = LISTINGS.filter((item) => item.postId === postId);

    modalEyebrow.textContent = `同篇交易文拆解（共 ${postItems.length} 項商品）`;
    modalTitle.textContent = post.title;

    const itemsHtml = postItems
      .map((item) => {
        const isHighlighted = item.id === highlightItemId;
        const expText =
          item.expiryDate === "無期限" ? "無期限" : item.expiryDate.replace(/-/g, "/");
        return `
          <div class="modal-offer-row" style="${
            isHighlighted ? "border-color: var(--accent); background: var(--accent-soft);" : ""
          }">
            <div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                ${renderStatusBadge(item.status)}
                ${item.bulkOnly ? `<span class="bulk-tag">限全收</span>` : ""}
                <strong>${escapeHtml(item.title)}</strong>
              </div>
              <div class="muted-small" style="margin-top:3px;">
                數量：${escapeHtml(item.quantityText)} · 兌換期限：${escapeHtml(expText)} · ${escapeHtml(
          item.specNote
        )}
              </div>
            </div>
            <div style="display:flex; align-items:center; gap:8px;">
              <strong class="num" style="font-size:16px;">${escapeHtml(item.priceDisplay)}</strong>
              ${
                item.standardProductId
                  ? `<button type="button" class="btn-chart" data-switch-product="${item.standardProductId}">📈 看行情</button>`
                  : `<span class="muted-small">無歷史曲線</span>`
              }
            </div>
          </div>
        `;
      })
      .join("");

    modalBody.innerHTML = `
      <div class="post-meta-box">
        <p><strong>賣家 ID：</strong>${escapeHtml(post.author)} · 發文 ${formatMinutesAgo(
      post.postedMinutesAgo
    )}（最後編輯於 ${formatMinutesAgo(post.lastEditedMinutesAgo)}）</p>
        <p><strong>付款方式：</strong>${escapeHtml(post.paymentMethods.join(" / "))}　<strong>交付方式：</strong>${escapeHtml(
      post.deliveryMethods.join(" / ")
    )}</p>
        <p><strong>摘要備註：</strong>${escapeHtml(post.note)}</p>
      </div>

      <div>
        <h4 style="margin:0 0 8px; font-size:15px;">本篇交易文上架商品庫存</h4>
        <div class="modal-offers-list">${itemsHtml}</div>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
        <span class="muted-small">為保護個資與遵守版權，聯絡與匯款請回 PTT 站內信進行。</span>
        <a class="btn-ptt" href="${escapeHtml(post.pttUrl)}" target="_blank" rel="noopener noreferrer">前往 PTT 原文站內信 ↗</a>
      </div>
    `;

    showModal();
    modalBody.scrollTop = 0;

    modalBody.querySelectorAll("[data-switch-product]").forEach((btn) => {
      btn.addEventListener("click", () => openProductModal(btn.dataset.switchProduct, 14));
    });
  }

  // ---------- 主題切換 ----------

  function syncThemeIcons(theme) {
    const moon = document.getElementById("theme-icon-moon");
    const sun = document.getElementById("theme-icon-sun");
    if (moon && sun) {
      moon.classList.toggle("hidden", theme === "dark");
      sun.classList.toggle("hidden", theme !== "dark");
    }
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    syncThemeIcons(theme);
    try {
      localStorage.setItem("ecoupon_theme", theme);
    } catch (_) {}
  }

  async function tryLoadRemoteJson() {
    if (!window.location.protocol.startsWith("http")) return false;
    try {
      const [listRes, trendRes] = await Promise.all([
        fetch("data/listings.json", { cache: "no-cache" }),
        fetch("data/trends.json", { cache: "no-cache" }),
      ]);
      if (!listRes.ok || !trendRes.ok) return false;
      const listJson = await listRes.json();
      const trendJson = await trendRes.json();
      if (!Array.isArray(listJson.listings) || listJson.listings.length === 0) return false;

      LISTINGS = listJson.listings;
      POSTS = listJson.posts || {};
      AFFILIATE_DEALS = listJson.affiliateDeals || AFFILIATE_DEALS;
      LAST_SYNC_TEXT = listJson.lastSyncText || LAST_SYNC_TEXT;
      GENERATED_AT = listJson.generatedAt || GENERATED_AT;
      LATEST_POST_AT = listJson.latestPostAt || trendJson.latestPostAt || LATEST_POST_AT;
      STANDARD_PRODUCTS = trendJson.standardProducts || {};
      normalizeRateProductsInPlace();
      refreshLiveRelativeTimes();
      statsCache.clear();
      dealCache.clear();
      state.heroProductId = pickDefaultHeroProductId();
      return true;
    } catch (_) {
      return false;
    }
  }

  // ---------- 初始化事件綁定 ----------

  async function init() {
    await tryLoadRemoteJson();

    // 支援 URL 參數深層連結：?product=<id>&q=<關鍵字>&brand=<品牌>
    const urlParams = new URLSearchParams(window.location.search);
    const paramProduct = urlParams.get("product");
    const paramQuery = urlParams.get("q");
    const paramBrand = urlParams.get("brand");
    if (paramProduct && STANDARD_PRODUCTS[paramProduct]) {
      state.heroProductId = paramProduct;
    } else if (!state.heroProductId) {
      state.heroProductId = pickDefaultHeroProductId();
    }
    if (paramBrand && CATEGORIES.includes(paramBrand)) {
      state.category = paramBrand;
    }
    if (paramQuery) {
      state.search = paramQuery.trim();
    }

    const availableCount = LISTINGS.filter((x) => x.status === "available").length;
    document.getElementById("header-stock-count").textContent = availableCount;
    document.getElementById("header-sync-time").textContent = LAST_SYNC_TEXT;

    // 同步 head 腳本已套用的深淺主題圖示
    const currentTheme = document.documentElement.getAttribute("data-theme") || "light";
    syncThemeIcons(currentTheme);

    document.getElementById("theme-toggle").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme");
      applyTheme(cur === "dark" ? "light" : "dark");
    });

    // 搜尋輸入與 "/" 快速聚焦（致敬 PTT 搜尋習慣）
    const searchInput = document.getElementById("search-input");
    if (state.search) {
      searchInput.value = state.search;
    }
    searchInput.addEventListener("input", (e) => {
      state.search = e.target.value;
      renderCategories();
      renderListings();
    });

    document.addEventListener("keydown", (e) => {
      if (
        e.key === "/" &&
        document.activeElement !== searchInput &&
        !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)
      ) {
        e.preventDefault();
        searchInput.focus();
      }
    });

    // 篩選開關
    document.getElementById("filter-available").addEventListener("change", (e) => {
      state.onlyAvailable = e.target.checked;
      renderCategories();
      renderListings();
    });

    document.getElementById("filter-below-avg").addEventListener("change", (e) => {
      state.onlyBelowAvg = e.target.checked;
      renderCategories();
      renderListings();
    });

    // 排序
    document.getElementById("sort-select").addEventListener("change", (e) => {
      state.sort = e.target.value;
      renderListings();
    });

    // 列表 / 卡片切換
    document.querySelectorAll(".view-switcher .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".view-switcher .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.view = btn.dataset.view;
        renderListings();
      });
    });

    // 手機版下拉選單切換商品行情
    const heroSelect = document.getElementById("hero-product-select");
    if (heroSelect) {
      heroSelect.addEventListener("change", (e) => {
        state.heroProductId = e.target.value;
        renderHeroTrend();
      });
    }

    // 頂部價格曲線時間區間切換
    document.querySelectorAll("#hero-range-selector .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#hero-range-selector .seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.heroDays = Number(btn.dataset.days);
        renderHeroTrend();
      });
    });

    // 收合 / 展開頂部曲線面板
    const toggleHeroBtn = document.getElementById("toggle-hero-chart");
    const heroBody = document.getElementById("hero-chart-body");
    toggleHeroBtn.addEventListener("click", () => {
      state.heroCollapsed = !state.heroCollapsed;
      heroBody.classList.toggle("collapsed", state.heroCollapsed);
      toggleHeroBtn.textContent = state.heroCollapsed ? "展開圖表 ▼" : "收合圖表 ▲";
      if (!state.heroCollapsed) {
        renderPriceChart(
          document.getElementById("hero-chart-container"),
          state.heroProductId,
          state.heroDays
        );
      }
    });

    // Modal 關閉事件
    modalCloseBtn.addEventListener("click", closeModal);
    modalEl.addEventListener("click", (e) => {
      if (e.target === modalEl) closeModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !modalEl.classList.contains("hidden")) closeModal();
    });

    // 電腦版右下角浮動廣告關閉事件
    const floatingAd = document.getElementById("floating-ad");
    const floatingAdClose = document.getElementById("floating-ad-close");
    if (floatingAd && floatingAdClose) {
      floatingAdClose.addEventListener("click", () => {
        floatingAd.classList.add("hidden");
      });
    }

    // 看板唯讀提醒條關閉按鈕
    const boardBanner = document.getElementById("board-status-banner");
    const boardBannerClose = document.getElementById("board-status-close");
    if (boardBanner && boardBannerClose) {
      boardBannerClose.addEventListener("click", () => {
        boardBanner.classList.add("hidden");
      });
    }

    renderBoardStatusBanner();
    renderHeroTrend();
    renderCategories();
    renderListings();
    renderSidebar();

    // 視窗寬度調整（含切換手機/桌面預覽）時自動重繪圖表，保持 1:1 比例清晰
    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!state.heroCollapsed) {
          renderPriceChart(
            document.getElementById("hero-chart-container"),
            state.heroProductId,
            state.heroDays
          );
        }
        if (!modalEl.classList.contains("hidden") && state.modalProductId) {
          const modalChartEl = document.getElementById("modal-chart-container");
          if (modalChartEl) {
            renderPriceChart(modalChartEl, state.modalProductId, state.modalDays);
          }
        }
      }, 150);
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
