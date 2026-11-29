const drop = document.getElementById("mask-drop");
if (drop) {
    const picker = document.getElementById("mask-files");
    drop.addEventListener("dragover", event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        drop.classList.add("drag-over");
    });
    drop.addEventListener("dragleave", event => {
        if (!drop.contains(event.relatedTarget)) drop.classList.remove("drag-over");
    });
    drop.addEventListener("drop", event => {
        event.preventDefault();
        drop.classList.remove("drag-over");
        const files = event.dataTransfer.files;
        if (files.length) picker.files = files;
    });
}

const keyword = document.getElementById("mask-keyword");
function fillKeyword(text) {
    if (!keyword || !text.trim()) return;
    keyword.value = text.trim().slice(0, 120);
    document.getElementById("mask-keyword-notice").textContent = "語句を入力しました。「語句を登録して検索」を押すと、全ファイルを検索します。";
    keyword.focus();
}

document.getElementById("selection-keyword")?.addEventListener("click", () => {
    const selected = window.getSelection();
    const text = document.getElementById("recognized-text");
    if (text.contains(selected.anchorNode) && text.contains(selected.focusNode)) fillKeyword(selected.toString());
});

const data = document.getElementById("mask-page-data");
const candidatePanel = document.querySelector(".mask-candidates");
if (candidatePanel && window.matchMedia("(max-width: 720px)").matches) candidatePanel.open = false;
const candidateForms = new Map(Array.from(document.querySelectorAll("[data-candidate]"),
    form => [form.dataset.candidate, form]));
for (const form of candidateForms.values()) {
    const submit = form.querySelector(".save-candidate");
    submit.hidden = true;
    form.addEventListener("change", () => form.requestSubmit(submit));
}
if (data) {
    const page = JSON.parse(data.textContent);
    const overlay = document.getElementById("mask-overlay");
    const image = document.getElementById("mask-image");
    const showReading = document.getElementById("show-reading");
    const draw = document.getElementById("draw-mask");
    const pick = document.getElementById("pick-keyword");
    const rectangleForm = document.getElementById("rectangle-form");
    const rectangleSave = document.getElementById("rectangle-save");
    const rectangleStatus = document.getElementById("rectangle-status");
    const hint = document.getElementById("mask-hint");
    const categories = ["人名", "メールアドレス", "電話番号", "顔", "手動範囲", "任意キーワード"];
    const svgNS = "http://www.w3.org/2000/svg";
    let mode = "";
    let gesture = null;

    function addLayer(className) {
        const layer = document.createElementNS(svgNS, "g");
        layer.setAttribute("class", className);
        overlay.append(layer);
        return layer;
    }

    const recognized = addLayer("mask-recognized");
    const highlights = addLayer("mask-highlights");
    const draft = addLayer("mask-draft");

    function place(rect, [x0, y0, x1, y1]) {
        rect.setAttribute("x", x0 * 1000);
        rect.setAttribute("y", y0 * 1000);
        rect.setAttribute("width", (x1 - x0) * 1000);
        rect.setAttribute("height", (y1 - y0) * 1000);
    }

    function rectangle(layer, box, className) {
        const rect = document.createElementNS(svgNS, "rect");
        place(rect, box);
        rect.setAttribute("class", className);
        rect.setAttribute("vector-effect", "non-scaling-stroke");
        layer.append(rect);
        return rect;
    }

    function showRegions() {
        recognized.classList.toggle("mask-regions-visible", showReading.checked || mode === "keyword");
    }

    for (const region of page.regions) {
        if (region.box[0] >= region.box[2] || region.box[1] >= region.box[3]) continue;
        const low = region.confidence !== null && region.confidence < page.threshold;
        rectangle(recognized, region.box, low ? "mask-low-confidence" : "mask-reading-box");
    }

    for (const candidate of page.candidates) {
        const color = categories.indexOf(candidate.category);
        const className = "mask-highlight mask-color-" + color + (candidate.enabled ? "" : " mask-disabled");
        for (const box of candidate.boxes) {
            const rect = rectangle(highlights, box, className);
            rect.addEventListener("click", () => {
                if (mode) return;
                const form = candidateForms.get(candidate.id);
                form.elements.enabled.checked = !form.elements.enabled.checked;
                form.requestSubmit(form.querySelector(".save-candidate"));
            });
        }
    }

    const outline = rectangle(draft, [0, 0, 0, 0], "mask-outline");
    showReading.addEventListener("change", showRegions);

    function waitForRectangle() {
        rectangleSave.disabled = true;
        rectangleStatus.textContent = "画像上をドラッグして、隠す範囲を囲んでください。";
    }

    function selectMode(next) {
        mode = next;
        gesture = null;
        image.classList.toggle("mask-selecting", Boolean(next));
        draw.setAttribute("aria-pressed", next === "manual");
        pick.setAttribute("aria-pressed", next === "keyword");
        rectangleForm.hidden = next !== "manual";
        hint.hidden = next === "manual";
        waitForRectangle();
        place(outline, [0, 0, 0, 0]);
        showRegions();
        hint.textContent = next === "keyword"
            ? "画像で認識された文字をドラッグすると、「語句」欄に入力されます。"
            : "色付きの候補を選ぶと、適用と解除を切り替えます。";
    }

    draw.addEventListener("click", () => selectMode(mode === "manual" ? "" : "manual"));
    pick.addEventListener("click", () => selectMode(mode === "keyword" ? "" : "keyword"));
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && mode) selectMode("");
    });

    function coordinate(event) {
        const box = overlay.getBoundingClientRect();
        const unit = value => Math.min(1, Math.max(0, value));
        return [unit((event.clientX - box.left) / box.width), unit((event.clientY - box.top) / box.height)];
    }

    function bounds(event) {
        const [x, y] = coordinate(event);
        const [startX, startY] = gesture.start;
        return [Math.min(x, startX), Math.min(y, startY), Math.max(x, startX), Math.max(y, startY)];
    }

    overlay.addEventListener("pointerdown", event => {
        if (!mode || !event.isPrimary || event.button !== 0) return;
        event.preventDefault();
        overlay.setPointerCapture(event.pointerId);
        gesture = {id: event.pointerId, start: coordinate(event)};
        if (mode === "manual") waitForRectangle();
        place(outline, bounds(event));
    });

    overlay.addEventListener("pointermove", event => {
        if (gesture?.id === event.pointerId) place(outline, bounds(event));
    });
    overlay.addEventListener("pointercancel", () => {
        gesture = null;
        place(outline, [0, 0, 0, 0]);
    });

    overlay.addEventListener("pointerup", event => {
        if (gesture?.id !== event.pointerId) return;
        const box = bounds(event);
        gesture = null;
        place(outline, box);
        const [left, top, right, bottom] = box;
        if (right - left < 0.003 || bottom - top < 0.003) {
            place(outline, [0, 0, 0, 0]);
            return;
        }
        if (mode === "manual") {
            ["x0", "y0", "x1", "y1"].forEach((key, index) => rectangleForm.elements[key].value = box[index]);
            rectangleSave.disabled = false;
            rectangleStatus.textContent = "範囲を選択しました。方式を選び「範囲を保存」を押してください。";
        } else if (mode === "keyword") {
            const text = document.getElementById("recognized-text")?.textContent ?? "";
            const chosen = page.regions.filter(({box: [x0, y0, x1, y1]}) =>
                (x0 + x1) / 2 >= left && (x0 + x1) / 2 <= right && (y0 + y1) / 2 >= top && (y0 + y1) / 2 <= bottom);
            const pieces = [];
            let last = null;
            for (const region of chosen) {
                const gap = last === null ? "" : text.slice(last, region.start);
                if (gap) pieces.push(gap.trim() ? " " : gap);
                pieces.push(text.slice(region.start, region.end));
                last = region.end;
            }
            if (pieces.length) {
                selectMode("");
                fillKeyword(pieces.join("").replace(/\s+/g, " "));
            } else {
                hint.textContent = "選んだ範囲に認識された文字がありません。別の範囲を選ぶか、「語句」に直接入力してください。";
            }
        }
    });
}
