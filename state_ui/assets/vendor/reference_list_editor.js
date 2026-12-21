function referenceListEditor(cell, onRendered, success, cancel, editorParams) {
  const multiple = __MULTIPLE__;
  const field = cell.getColumn().getField();
  const names = cell.getTable().options.displayMaps?.[field] || {};
  const row = cell.getRow().getData();
  const rawValues = row.__lookupRawValues || {};
  const raw = Object.prototype.hasOwnProperty.call(rawValues, field)
    ? rawValues[field] : cell.getValue();
  const current = Array.isArray(raw) ? raw : raw == null || raw === "" ? [] : [raw];
  const selected = new Set(current.map(String));
  const original = Array.from(selected);
  const options = Object.entries(names)
    .filter(([id]) => id !== "")
    .map(([id, label], order) => ({id, label: String(label), order}));
  for (const id of selected) {
    if (!options.some(option => option.id === id)) {
      options.push({id, label: id, order: options.length});
    }
  }

  const editor = document.createElement("div");
  editor.tabIndex = -1;
  editor.textContent = multiple ? "Выбрать значения…" : "Выбрать значение…";
  Object.assign(editor.style, {
    width: "100%", height: "100%", boxSizing: "border-box", padding: "5px 8px",
    overflow: "hidden", whiteSpace: "nowrap", textOverflow: "ellipsis",
    background: "#fff", cursor: "pointer",
  });

  const popup = document.createElement("div");
  popup.className = "molniya-reference-editor";
  popup.setAttribute("role", "dialog");
  popup.setAttribute("aria-label", multiple ? "Выбор нескольких значений" : "Выбор значения");
  popup.innerHTML = `<style>
    .molniya-reference-editor {
      position: fixed; z-index: 100000; display: flex; flex-direction: column;
      box-sizing: border-box; min-height: 150px; max-height: 360px;
      background: #fff; color: #303030; border: 1px solid #dedede;
      border-radius: 8px; box-shadow: 0 8px 24px rgba(0, 0, 0, .20);
      font: 13px Arial, sans-serif;
    }
    .molniya-reference-editor * { box-sizing: border-box; }
    .molniya-reference-editor__search {
      flex: none; width: calc(100% - 20px); margin: 10px; padding: 8px 10px;
      border: 1px solid #bdbdbd; border-radius: 5px; font: inherit; outline: none;
    }
    .molniya-reference-editor__search:focus { border-color: #1976d2; }
    .molniya-reference-editor__count {
      flex: none; padding: 0 12px 6px; color: #777; font-size: 11px;
    }
    .molniya-reference-editor__list {
      flex: 1; min-height: 0; overflow-y: auto; overscroll-behavior: contain;
      border-top: 1px solid #eee; border-bottom: 1px solid #eee;
    }
    .molniya-reference-editor__option {
      display: flex; align-items: center; gap: 10px; width: 100%; min-height: 34px;
      padding: 7px 12px; cursor: pointer; overflow-wrap: anywhere;
    }
    .molniya-reference-editor__option:hover { background: #f2f6fb; }
    .molniya-reference-editor__option--other { color: #777; }
    .molniya-reference-editor__option input { flex: none; margin: 0; accent-color: #1976d2; }
    .molniya-reference-editor__empty { padding: 14px 12px; color: #777; }
    .molniya-reference-editor__actions {
      flex: none; display: flex; justify-content: flex-end; gap: 8px; padding: 9px 10px;
    }
    .molniya-reference-editor__actions button {
      border: 0; border-radius: 5px; padding: 7px 10px; font: inherit; cursor: pointer;
    }
    .molniya-reference-editor__cancel { background: #f2f2f2; color: #333; }
    .molniya-reference-editor__save { background: #1976d2; color: #fff; }
  </style>`;

  const search = document.createElement("input");
  search.className = "molniya-reference-editor__search";
  search.type = "search";
  search.placeholder = "Поиск по названию";
  search.setAttribute("aria-label", "Поиск по названию");
  const count = document.createElement("div");
  count.className = "molniya-reference-editor__count";
  const list = document.createElement("div");
  list.className = "molniya-reference-editor__list";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-multiselectable", String(multiple));
  const actions = document.createElement("div");
  actions.className = "molniya-reference-editor__actions";
  const cancelButton = document.createElement("button");
  cancelButton.className = "molniya-reference-editor__cancel";
  cancelButton.type = "button";
  cancelButton.textContent = "Отмена";
  const saveButton = document.createElement("button");
  saveButton.className = "molniya-reference-editor__save";
  saveButton.type = "button";
  saveButton.textContent = "Сохранить";
  actions.append(cancelButton, saveButton);
  popup.append(search, count, list, actions);

  const normalize = value => String(value).normalize("NFKC").toLocaleLowerCase().trim();
  const render = () => {
    const query = normalize(search.value);
    const rank = option => {
      if (!query) return 0;
      const label = normalize(option.label);
      if (label === query) return 0;
      if (label.startsWith(query)) return 1;
      return label.includes(query) ? 2 : 3;
    };
    const sorted = options.slice().sort((a, b) =>
      rank(a) - rank(b)
      || Number(selected.has(b.id)) - Number(selected.has(a.id))
      || a.order - b.order
    );
    const fragment = document.createDocumentFragment();
    for (const option of sorted) {
      const choice = document.createElement("label");
      choice.className = "molniya-reference-editor__option";
      if (query && rank(option) === 3) choice.classList.add("molniya-reference-editor__option--other");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = selected.has(option.id);
      checkbox.setAttribute("aria-label", option.label);
      const label = document.createElement("span");
      label.textContent = option.label;
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          if (!multiple) selected.clear();
          selected.add(option.id);
        } else {
          selected.delete(option.id);
        }
        render();
        list.scrollTop = 0;
      });
      choice.append(checkbox, label);
      fragment.appendChild(choice);
    }
    if (!sorted.length) {
      const empty = document.createElement("div");
      empty.className = "molniya-reference-editor__empty";
      empty.textContent = "В справочнике нет значений";
      fragment.appendChild(empty);
    }
    list.replaceChildren(fragment);
    const selectedText = multiple
      ? `Выбрано: ${selected.size}`
      : selected.size ? "Выбрано одно значение" : "Значение не выбрано";
    const resultText = query
      ? `Совпадений: ${sorted.filter(option => rank(option) < 3).length}`
      : `Всего: ${options.length}`;
    count.textContent = `${selectedText} · ${resultText}`;
  };

  const place = () => {
    const rect = cell.getElement().getBoundingClientRect();
    const width = Math.min(340, Math.max(180, window.innerWidth - 16));
    const below = window.innerHeight - rect.bottom - 8;
    const above = rect.top - 8;
    const openBelow = below >= 260 || below >= above;
    const available = Math.max(150, openBelow ? below : above);
    popup.style.width = `${width}px`;
    popup.style.maxHeight = `${Math.min(360, available)}px`;
    popup.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
    popup.style.top = `${openBelow ? Math.max(8, rect.bottom + 3)
      : Math.max(8, rect.top - popup.offsetHeight - 3)}px`;
  };

  let observer;
  let closed = false;
  const cleanup = () => {
    if (closed) return false;
    closed = true;
    observer?.disconnect();
    document.removeEventListener("pointerdown", outside, true);
    window.removeEventListener("scroll", place, true);
    window.removeEventListener("resize", place);
    popup.remove();
    return true;
  };
  const abort = () => {
    if (cleanup()) cancel();
  };
  const commit = () => {
    if (closed) return;
    const ids = Array.from(selected);
    if (ids.length === original.length && ids.every((id, index) => id === original[index])) {
      abort();
      return;
    }
    const value = multiple ? ids : ids.length ? ids[0] : "";
    cleanup();
    success(value);
  };
  const outside = event => {
    if (!popup.contains(event.target) && !editor.contains(event.target)) abort();
  };

  search.addEventListener("input", () => {
    render();
    list.scrollTop = 0;
  });
  popup.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      abort();
    }
    event.stopPropagation();
  });
  cancelButton.addEventListener("click", abort);
  saveButton.addEventListener("click", commit);
  onRendered(() => {
    document.body.appendChild(popup);
    render();
    place();
    observer = new MutationObserver(() => {
      if (!editor.isConnected) cleanup();
    });
    observer.observe(cell.getElement(), {childList: true});
    document.addEventListener("pointerdown", outside, true);
    window.addEventListener("scroll", place, true);
    window.addEventListener("resize", place);
    search.focus({preventScroll: true});
  });
  return editor;
}
