export default function (e, cell, onRendered) {
  const table = cell.getTable();
  const field = cell.getColumn().getField();
  const title = (cell.getColumn().getDefinition() || {}).title || field;
  const displayMaps = table.options.displayMaps || {};
  const columnTypes = table.options.columnTypes || {};
  const fieldMap = displayMaps[field] || {};
  const rowData = cell.getRow().getData();
  const joined = rowData.__reference_labels;
  const entries = joined && Array.isArray(joined[field]) ? joined[field] : null;
  const rawValues = rowData.__lookupRawValues || {};
  const raw = Object.prototype.hasOwnProperty.call(rawValues, field)
    ? rawValues[field]
    : cell.getValue();

  const safe = (value) => String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");

  const hasOwn = (object, key) =>
    Object.prototype.hasOwnProperty.call(object, key);

  const keyToLabel = (key) => {
    if (key === null || key === undefined) return "";
    if (entries) {
      const match = entries.find((item) => String(item.id) === String(key));
      return match && match.name != null ? match.name : key;
    }
    return hasOwn(fieldMap, key) ? fieldMap[key] : key;
  };

  const hasRealSubstitution = (key) => {
    if (key === null || key === undefined) {
      return false;
    }
    return String(keyToLabel(key) ?? "") !== String(key ?? "");
  };

  const showKey = (key) => key === "" ? '""' : String(key ?? "");
  const formatDate = (value) => {
    if (value === null || value === undefined || value === "") return "";
    if (typeof value === "string") {
      const match = value.match(/^(\d{4}-\d{2}-\d{2})/);
      if (match) return match[1];
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    const pad = (item) => String(item).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  };
  const formatList = (values) =>
    `[${values.map((item) => `"${String(item ?? "")
      .replace(/\\/g, "\\\\")
      .replace(/"/g, '\\"')}"`).join(", ")}]`;

  const container = document.createElement("div");
  container.style.padding = "14px";
  container.style.boxSizing = "border-box";
  container.style.overflowY = "auto";

  let body = "";
  if (Array.isArray(raw)) {
    const keys = raw.length ? formatList(raw.map(showKey)) : "[]";
    const labels = raw.length
      ? raw.map(keyToLabel).join(", ")
      : (hasOwn(fieldMap, "") ? fieldMap[""] : "— Пусто —");
    const showKeys = raw.length > 0 && raw.some(hasRealSubstitution);

    body = showKeys
      ? `<div style="margin-bottom:10px;"><b>Ключи:</b> ${safe(keys)}</div>
         <div style="font-size:13px;"><b>Значения:</b> ${safe(labels)}</div>`
      : `<div><b>Значение:</b> ${safe(labels)}</div>`;
  } else {
    const displayRaw = columnTypes[field] === "дата" ? formatDate(raw) : raw;
    const key = showKey(displayRaw);
    const label = columnTypes[field] === "дата"
      ? displayRaw
      : keyToLabel(raw);
    body = hasRealSubstitution(raw)
      ? `<div style="margin-bottom:10px;"><b>Ключ:</b> ${safe(key)}</div>
         <div style="font-size:13px;"><b>Значение:</b> ${safe(label)}</div>`
      : `<div><b>Значение:</b> ${safe(label)}</div>`;
  }

  container.innerHTML = `
    <div style="font-weight:600; font-size:16px; margin-bottom:10px;">
      ${safe(title)}
    </div>
    ${body}
  `;
  return container;
}
