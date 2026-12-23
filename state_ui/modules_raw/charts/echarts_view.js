const libraryKey = Symbol.for("state-ui.echarts.loading");
const ink = "#3D435F";
const muted = "#666E87";
const fontFamily = 'Inter, "Segoe UI", sans-serif';
const legendFontSize = 12;
const legendInset = 14;
const legendIconWidth = 14;
const minimumPlotHeight = 360;
const comparisonBarLayout = { barGap: "8%", barCategoryGap: "30%" };
const compact = new Intl.NumberFormat("ru-RU", { notation: "compact", maximumFractionDigits: 1 });
const precise = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 6 });
const share = new Intl.NumberFormat("ru-RU", { style: "percent", minimumFractionDigits: 2, maximumFractionDigits: 2 });

function loadLibrary(url) {
    if (window.echarts) return Promise.resolve(window.echarts);
    if (!window[libraryKey]) {
        window[libraryKey] = new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = url;
            script.onload = () => window.echarts ? resolve(window.echarts) : reject(new Error("ECharts"));
            script.onerror = reject;
            document.head.append(script);
        }).catch(error => {
            delete window[libraryKey];
            throw error;
        });
    }
    return window[libraryKey];
}

function safe(text) {
    const escapes = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
    return String(text ?? "").replace(/[&<>"']/g, character => escapes[character]);
}

function shortNumber(value) {
    return Math.abs(value) >= 1000 ? compact.format(value) : precise.format(value);
}

function scale(value, power) {
    return power ? Math.sign(value) * Math.sqrt(Math.abs(value)) : value;
}

function tooltipCard(title, sections) {
    const bodyHeight = sections.length > 1 ? "min(144px, 22vh)" : "min(288px, 54vh)";
    const body = sections.map(({ heading, rows, total }) => {
        const headingHtml = heading ? `<div style="margin:6px 0 3px;font-weight:600">${safe(heading)}</div>` : "";
        const values = rows.map(({ name, color, value }) =>
            `<div class="chart-hover-row" style="display:grid;grid-template-columns:10px minmax(0,1fr) auto 53px;` +
            `align-items:center;gap:7px;line-height:24px">` +
            `<span aria-hidden="true" style="width:10px;height:10px;border-radius:50%;background:${safe(color)}"></span>` +
            `<span title="${safe(name)}" style="overflow:hidden;text-overflow:ellipsis">${safe(name)}</span>` +
            `<b style="text-align:right">${safe(precise.format(value))}</b>` +
            `<span style="color:#bac4cf;text-align:right">${total ? safe(share.format(value / total)) : "—"}</span></div>`
        ).join("");
        return `${headingHtml}<div style="max-height:${bodyHeight};overflow-y:auto;overscroll-behavior:contain;` +
            `scrollbar-width:thin;scrollbar-color:#65717b transparent">${values}</div>` +
            `<div class="chart-hover-total" style="display:grid;grid-template-columns:1fr auto 53px;gap:7px;` +
            `margin-top:6px;padding-top:7px;border-top:1px solid #59616a;font-weight:700">` +
            `<span title="Сумма показанных значений">Всего</span><span>${safe(precise.format(total))}</span>` +
            `<span style="text-align:right">${total ? "100 %" : "—"}</span></div>`;
    }).join("");
    return `<div class="chart-hover-card" style="box-sizing:border-box;min-width:min(248px,calc(100vw - 30px));` +
        `max-width:min(490px,calc(100vw - 30px));padding:11px 14px 12px;color:#fff;` +
        `font:12px/1.4 Inter,'Segoe UI',sans-serif;font-variant-numeric:tabular-nums">` +
        `<div style="color:#bac4cf;margin-bottom:5px;white-space:normal">${safe(title)}</div>${body}</div>`;
}

function cartesianTooltip(params, preview) {
    const points = params.filter(point => point.data?.raw != null && point.data?.metric != null);
    if (!points.length) return "";
    const byMetric = new Map();
    for (const point of points) {
        if (!byMetric.has(point.seriesType)) byMetric.set(point.seriesType, []);
        byMetric.get(point.seriesType).push(point);
    }
    const sections = Array.from(byMetric.values(), series => {
        const rows = series.map(point => ({ name: point.seriesName, color: point.color, value: point.data.raw }));
        return {
            heading: preview.kind === "combo" ? series[0].data.metric : "",
            rows, total: rows.reduce((sum, row) => sum + row.value, 0),
        };
    });
    const point = points[0];
    return tooltipCard(preview.periods[point.dataIndex] ?? point.axisValue, sections);
}

function comparisonTooltip(item, preview, selected) {
    const position = item.dataIndex * preview.years.length + item.data?.yearIndex;
    const rows = preview.series.flatMap(({ name, values }, index) => {
        const value = values[position];
        return value == null || selected[name] === false ? []
            : [{ name, color: preview.colors[index % preview.colors.length], value }];
    });
    if (!rows.length) return "";
    return tooltipCard(preview.periods[position], [{ rows, total: rows.reduce((sum, row) => sum + row.value, 0) }]);
}

function valueAxis(title, power, side) {
    return {
        type: "value",
        name: title,
        position: side,
        nameTextStyle: { color: ink, align: side === "right" ? "right" : "left" },
        axisLabel: { color: muted, formatter: tick => shortNumber(power ? Math.sign(tick) * tick ** 2 : tick) },
        splitLine: { show: side === "left", lineStyle: { color: "#E9EBF4" } },
    };
}

function stackPoints(series, size, selected) {
    const positive = Array(size).fill(0);
    const negative = Array(size).fill(0);
    const present = Array(size).fill(false);
    const bounds = series.map(entry => entry.values.map((value, index) => {
        if (value === null || selected[entry.name] === false) return null;
        present[index] = true;
        const totals = value < 0 ? negative : positive;
        const start = totals[index];
        totals[index] += value;
        return [start, totals[index]];
    }));
    return { bounds, positive, negative, present };
}

function usesStack(kind) {
    return kind === "stacked" || kind === "combo" || kind === "year_comparison";
}

function lineSeries({ name, values, id, color, metric, axis = 0 }, preview) {
    return {
        id, name, type: "line", yAxisIndex: axis, z: 4,
        itemStyle: { color }, lineStyle: { width: 2 },
        symbol: "circle", symbolSize: 6, showSymbol: preview.categories.length <= 60,
        label: {
            show: preview.labels && preview.categories.length * preview.series.length <= 80,
            position: "top", color: ink, fontSize: 10,
            formatter: ({ data }) => shortNumber(data.raw),
        },
        labelLayout: { hideOverlap: true },
        data: values.map(raw => raw === null ? null : { value: scale(raw, preview.power), raw, metric }),
    };
}

function totalSeries(totals, side, power) {
    return {
        id: `total-${side}`, name: `total-${side}`, type: "scatter", silent: true,
        symbolSize: 1, z: 5, itemStyle: { color: "transparent" }, tooltip: { show: false },
        label: { show: true, position: side, color: ink, fontSize: 11, fontWeight: 600,
            formatter: ({ data }) => shortNumber(data.raw) },
        labelLayout: { hideOverlap: true },
        data: totals.map((raw, index) => raw === null ? null : { value: [index, scale(raw, power)], raw }),
    };
}

function barTotalSeries(totals, side, { stack, name, layout }) {
    const id = `${stack}-total-${side}`;
    // Нулевой сегмент удерживает подпись у своего столбца в группе.
    return {
        id, name: name ?? id, type: "bar", stack, stackStrategy: side === "top" ? "positive" : "negative",
        ...layout, silent: true, z: 5, itemStyle: { color: "transparent" }, tooltip: { show: false },
        label: { show: true, position: side, color: ink, fontSize: 11, fontWeight: 600,
            formatter: ({ data }) => shortNumber(data.raw) },
        labelLayout: { hideOverlap: true },
        data: totals.map(raw => raw === null ? null : { value: 0, raw }),
    };
}

function cartesianSeries(preview, selected, group) {
    const { kind, series, categories, metricTitle, secondaryTitle, colors, power, labels } = preview;
    const stacked = usesStack(kind);
    const totalLabels = preview.totalLabels ?? labels;
    const stack = stacked ? stackPoints(series, categories.length, selected) : null;
    const labelHeight = stacked && series.length > 1 ? (scale(Math.max(...stack.positive), power) -
        scale(Math.min(...stack.negative), power)) * 0.05 : 0;
    const result = series.flatMap((entry, index) => {
        const color = colors[index % colors.length];
        if (kind === "line") {
            return [lineSeries({ ...entry, id: `line-${index}`, color, metric: metricTitle }, preview)];
        }
        const id = group ? `${group.id}-bar-${index}` : `bar-${index}`;
        const stackId = stacked ? group?.id ?? "values" : totalLabels ? id : undefined;
        const bar = {
            id,
            name: entry.name, type: "bar", barMaxWidth: 58,
            stack: stackId,
            ...(group ? comparisonBarLayout : {}),
            itemStyle: { color, ...(group ? { opacity: group.opacity } : {}) }, emphasis: { focus: "series" },
            label: { show: labels, position: "inside", color: "white", fontSize: 10, ...(group ? { opacity: 1 } : {}) },
            labelLayout: { hideOverlap: true },
            data: entry.values.map((raw, position) => {
                if (raw === null) return null;
                const bounds = stack?.bounds[index][position];
                // Преобразуем границы накопленной суммы, чтобы столбец соответствовал шкале Y.
                const value = bounds ? scale(bounds[1], power) - scale(bounds[0], power) : scale(raw, power);
                const label = { show: labels && Math.abs(value) > labelHeight, formatter: shortNumber(raw) };
                return { value, raw, metric: metricTitle, label,
                    ...(group ? { yearIndex: group.index } : {}) };
            }),
        };
        if (kind === "combo") {
            return [bar, lineSeries({ name: entry.lineName, values: entry.lineValues, id: `line-${index}`,
                color: series.length === 1 ? "#2D355E" : color, metric: secondaryTitle, axis: 1 }, preview)];
        }
        if (!stacked && totalLabels) {
            const column = { stack: stackId, name: entry.name };
            return [bar, barTotalSeries(entry.values.map(value => value < 0 ? null : value), "top", column),
                barTotalSeries(entry.values.map(value => value < 0 ? value : null), "bottom", column)];
        }
        return [bar];
    });
    if (stacked && totalLabels) {
        const positive = stack.positive.map((value, index) =>
            value || (stack.present[index] && !stack.negative[index] ? 0 : null));
        const negative = stack.negative.map(value => value || null);
        if (group) {
            const column = { stack: group.id, layout: comparisonBarLayout };
            result.push(barTotalSeries(positive, "top", column), barTotalSeries(negative, "bottom", column));
        } else {
            result.push(totalSeries(positive, "top", power), totalSeries(negative, "bottom", power));
        }
    }
    return result;
}

function chartPreview(data) {
    if (data.kind !== "year_comparison" || data.years) return data;
    // Уже открытая страница может получить новый отрисовщик с прежними данными по месяцам.
    const { categories, yearsPerMonth, axisLabels } = data;
    const years = categories.slice(0, yearsPerMonth).map(category => Number(category.slice(0, -3)));
    const months = categories.filter((_, index) => index % yearsPerMonth === 0)
        .map(category => axisLabels[category].split("\n")[1]);
    return { ...data, categories: months, years, groupTitle: years.join(" → ") };
}

function chartSeries(preview, selected) {
    if (preview.kind !== "year_comparison") return cartesianSeries(preview, selected);
    const { years, categories } = preview;
    return years.flatMap((year, index) => {
        const series = preview.series.map(({ name, values }) => ({ name,
            values: categories.map((_, month) => values[month * years.length + index]) }));
        return cartesianSeries({ ...preview, series }, selected,
            { id: `year-${year}`, index, opacity: 1 - 0.24 * index / (years.length - 1) });
    });
}

function legendOptions(preview, width, format, paged = false) {
    const names = preview.kind === "pie" ? preview.slices.map(slice => slice.name)
        : preview.series.flatMap(entry => preview.kind === "combo" ? [entry.name, entry.lineName] : [entry.name]);
    const pageControlsWidth = paged ? 80 : 0;
    const textWidth = Math.max(1, width - 2 * legendInset - legendIconWidth - 10 - pageControlsWidth);
    const font = `${legendFontSize}px ${fontFamily}`;
    const data = names.map(name => format.getTextRect(name, font).width > textWidth
        ? {
            name, textStyle: { width: textWidth, overflow: paged ? "truncate" : "breakAll" },
            tooltip: { show: paged, formatter: () => safe(name), padding: [6, 8], textStyle: { color: "white" } },
        }
        : name);
    return {
        type: paged ? "scroll" : "plain", left: legendInset, right: legendInset, bottom: 6, padding: 0,
        icon: "circle", itemWidth: legendIconWidth,
        textStyle: { color: muted, fontSize: legendFontSize, fontFamily },
        show: preview.kind === "pie" || names.length > 1, data,
    };
}

function legendHeight(chart) {
    const legend = chart.getModel().getComponent("legend");
    return legend.get("show") ? Math.ceil(chart.getViewOfComponentModel(legend).group.getBoundingRect().height) : 0;
}

function makeOptions(preview, getSelection, legend) {
    const common = {
        animation: false,
        backgroundColor: "#ffffff",
        color: preview.colors,
        textStyle: { fontFamily },
        legend,
        aria: { enabled: true },
        tooltip: {
            trigger: "item", confine: true, enterable: true, hideDelay: 220,
            backgroundColor: "#30383e", borderWidth: 0, padding: 0,
            extraCssText: "border-radius:4px;box-shadow:0 3px 12px #0004;",
        },
        toolbox: { right: 15, top: 5, feature: { saveAsImage: { title: "Сохранить PNG", pixelRatio: 2 } } },
    };
    if (preview.kind === "pie") {
        return {
            ...common,
            tooltip: { ...common.tooltip, formatter: item => {
                const selected = getSelection();
                const total = preview.slices.reduce((sum, slice) =>
                    sum + (selected[slice.name] === false ? 0 : slice.value), 0);
                return tooltipCard(preview.metricTitle, [{
                    rows: [{ name: item.name, color: item.color, value: item.value }], total,
                }]);
            } },
            series: [{ type: "pie", name: preview.metricTitle, center: ["50%", "47%"], radius: ["34%", "67%"],
                id: "pie", itemStyle: { borderColor: "#fff", borderWidth: 2 }, data: preview.slices,
                label: { show: preview.labels, position: "inside", color: "white", fontWeight: 600,
                    formatter: item => item.percent >= 4.5 ? `${item.percent}%` : "" },
                labelLayout: { hideOverlap: true } }],
        };
    }

    const combo = preview.kind === "combo";
    const comparison = preview.kind === "year_comparison";
    return {
        ...common,
        grid: { left: 13, right: combo ? 20 : 15, top: 49, bottom: 38, containLabel: true },
        tooltip: comparison
            ? { ...common.tooltip, formatter: item => comparisonTooltip(item, preview, getSelection()) }
            : { ...common.tooltip, trigger: "axis", axisPointer: { type: preview.kind === "line" ? "line" : "shadow" },
                formatter: points => cartesianTooltip(points, preview) },
        toolbox: { ...common.toolbox, feature: { ...common.toolbox.feature,
            dataZoom: { yAxisIndex: "none", title: { zoom: "Выбрать область", back: "Снять масштаб" } },
            restore: { title: "Сбросить" } } },
        dataZoom: [{ type: "inside", zoomOnMouseWheel: "shift", moveOnMouseWheel: false }],
        xAxis: {
            type: "category", data: preview.categories,
            name: preview.groupTitle, nameLocation: "middle", nameGap: 30,
            nameTextStyle: { color: ink },
            axisLine: { lineStyle: { color: "#CFD4E5" } }, axisTick: { show: false },
            axisLabel: { hideOverlap: true, color: muted, width: 105, overflow: "truncate" },
        },
        yAxis: [valueAxis(preview.metricTitle, preview.power, "left"),
            ...(combo ? [valueAxis(preview.secondaryTitle, preview.power, "right")] : [])],
        series: chartSeries(preview, {}),
    };
}

export function render({ model }) {
    const node = document.createElement("div");
    node.className = "charts-visualization";
    node.style.cssText = "position:relative;width:100%;height:100%;overflow-x:hidden;overflow-y:auto;";
    const surface = node.appendChild(document.createElement("div"));
    // Размер холста ECharts не должен влиять на размеры контейнера Panel.
    surface.style.cssText = "position:absolute;top:0;left:0;";
    let engine;
    let chart;
    let removed = false;
    let pending = true;
    let frame = 0;
    let previousWidth = 0;
    let previousHeight = 0;
    const getSelection = () => chart.getModel().getComponent("legend")?.get("selected") ?? {};

    function update() {
        frame = 0;
        const { clientWidth: width, clientHeight: height } = node;
        if (removed || !engine || !node.isConnected || width < 40 || !height) return;
        if (!pending && width === previousWidth && height === previousHeight) return;
        previousWidth = width;
        previousHeight = height;

        if (!chart) {
            chart = engine.init(surface, undefined, { width, height });
            // Сброс ECharts восстанавливает исходные отступы, поэтому заново учитываем высоту легенды.
            chart.on("restore", () => {
                previousHeight = 0;
                scheduleUpdate();
            });
            chart.on("legendselectchanged", event => {
                if (pending) return;
                const preview = chartPreview(model.data);
                if (usesStack(preview.kind)) {
                    chart.setOption({ series: chartSeries(preview, event.selected) });
                }
            });
        }

        const preview = chartPreview(model.data);
        const selected = pending ? {} : getSelection();
        const scrollDataIndex = pending ? 0 : chart.getModel().getComponent("legend").get("scrollDataIndex") ?? 0;
        const legend = legendOptions(preview, width, engine.format);
        if (chart.getWidth() !== width) chart.resize({ width, height: chart.getHeight() });
        if (pending) {
            chart.setOption(makeOptions(preview, getSelection, legend), { notMerge: true });
            pending = false;
            node.scrollTop = 0;
        } else {
            chart.setOption({ legend: { ...legend, selected } }, { replaceMerge: ["legend"] });
        }

        // Если строки легенды оставляют мало места для графика, включаем перелистывание.
        let labelsHeight = legendHeight(chart);
        if (labelsHeight > Math.max(36, Math.min(height / 4, height - minimumPlotHeight))) {
            const pagedLegend = legendOptions(preview, width, engine.format, true);
            chart.setOption({ legend: { ...pagedLegend, selected, scrollDataIndex } }, { replaceMerge: ["legend"] });
            labelsHeight = legendHeight(chart);
        }
        const legendSpace = labelsHeight ? labelsHeight + 12 : 0;
        if (preview.kind === "pie") {
            chart.setOption({ series: [{ id: "pie", bottom: legendSpace }] });
        } else {
            chart.setOption({ grid: { bottom: 38 + legendSpace } });
        }
        const chartHeight = Math.max(height, minimumPlotHeight + legendSpace);
        if (chart.getHeight() !== chartHeight) {
            chart.resize({ width, height: chartHeight });
        }
    }

    function scheduleUpdate() {
        if (!removed && !frame) frame = requestAnimationFrame(update);
    }

    const observer = new ResizeObserver(scheduleUpdate);
    observer.observe(node);
    model.on("data", () => {
        pending = true;
        scheduleUpdate();
    });
    model.on("remove", () => {
        removed = true;
        observer.disconnect();
        cancelAnimationFrame(frame);
        chart?.dispose();
    });
    loadLibrary(model.library).then(loaded => {
        engine = loaded;
        scheduleUpdate();
    }).catch(error => {
        console.error(error);
        node.textContent = "Не удалось загрузить график ECharts.";
    });
    return node;
}
