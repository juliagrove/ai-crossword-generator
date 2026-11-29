// Crossword UI: generation, keyboard play, progress, and account handoff.
const PENDING_RESTORE_KEY = "crossword_pending_restore";
let currentPlayer = null;
let currentSavedCrosswordId = null;
let crosswordSaved = false;
let savedSnapshot = null;
let pendingAction = null;
let activeModal = null;
let modalTrigger = null;
let toastTimer;

function readJson(id, fallback = null) {
    const element = document.getElementById(id);
    if (!element) return fallback;
    try { return JSON.parse(element.textContent); }
    catch { return fallback; }
}

function getCrosswordDataFromDom() {
    const solutionGrid = readJson("solution-grid-data");
    if (!Array.isArray(solutionGrid) || !solutionGrid.length) return null;
    return {
        solutionGrid,
        acrossClues: readJson("across-clues-data", []),
        downClues: readJson("down-clues-data", []),
        category: readJson("category-data", ""),
    };
}

function buildProgressGrid() {
    return Array.from(document.querySelectorAll(".crossword-table tr"), row =>
        Array.from(row.querySelectorAll("td"), cell => {
            const input = cell.querySelector(".crossword-input");
            return input ? input.value.toUpperCase() : "-";
        })
    );
}

function applyProgressGrid(progressGrid) {
    if (!Array.isArray(progressGrid)) return;
    document.querySelectorAll(".crossword-table tr").forEach((row, r) => {
        row.querySelectorAll("td").forEach((cell, c) => {
            const input = cell.querySelector(".crossword-input");
            const value = progressGrid[r]?.[c];
            if (input && typeof value === "string") input.value = value.toUpperCase().slice(0, 1);
        });
    });
}

function updatePageState() {
    const data = getCrosswordDataFromDom();
    document.body.classList.toggle("has-puzzle", !!data);
    const playLink = document.getElementById("play-link");
    if (playLink) playLink.textContent = data ? "New puzzle" : "Create a puzzle";
    document.title = data ? data.category + " · Play It Your Way" : document.title;
}

function savePuzzleStateToLocalStorage() {
    const container = document.getElementById("crossword-container");
    if (!container?.querySelector(".crossword-table")) return;
    try {
        // Keep the rendered grid so a trip through login never loses a puzzle.
        localStorage.setItem(PENDING_RESTORE_KEY, JSON.stringify({
            version: 2,
            html: container.innerHTML,
            progressGrid: buildProgressGrid(),
        }));
    } catch {
        showToast("Your browser couldn’t keep this puzzle for after login.");
    }
}

function restoreFromLocalStorageIfPresent() {
    const container = document.getElementById("crossword-container");
    if (!container || getCrosswordDataFromDom()) return false;
    try {
        const raw = localStorage.getItem(PENDING_RESTORE_KEY);
        if (!raw) return false;
        const state = JSON.parse(raw);
        if (state.version !== 2 || typeof state.html !== "string" || !Array.isArray(state.progressGrid)) {
            localStorage.removeItem(PENDING_RESTORE_KEY);
            showToast("This puzzle preview uses an older layout. Please create a new puzzle.");
            return false;
        }
        container.innerHTML = state.html;
        if (!getCrosswordDataFromDom()) {
            container.replaceChildren();
            localStorage.removeItem(PENDING_RESTORE_KEY);
            return false;
        }
        container.querySelectorAll(".puzzle-heading .eyebrow, .clues-panel-heading > span, .puzzle-footnote").forEach(el => el.remove());
        // Account controls must reflect the current session, not the saved markup.
        const actions = container.querySelector(".puzzle-actions");
        actions?.querySelectorAll("#save-crossword-btn, [data-save-login]").forEach(el => el.remove());
        if (actions) {
            const signedIn = document.body.dataset.authenticated === "true";
            const control = document.createElement(signedIn ? "button" : "a");
            control.className = "button button-primary";
            if (signedIn) {
                control.type = "button";
                control.id = "save-crossword-btn";
                control.dataset.saveUrl = document.body.dataset.saveUrl;
                control.textContent = "Save progress";
            } else {
                control.href = document.body.dataset.loginUrl;
                control.dataset.saveLogin = "";
                control.textContent = "Log in to save ↗";
            }
            actions.append(control);
        }
        container.querySelector("#saved-crossword-id")?.remove();
        applyProgressGrid(state.progressGrid);
        localStorage.removeItem(PENDING_RESTORE_KEY);
        return true;
    } catch {
        try { localStorage.removeItem(PENDING_RESTORE_KEY); } catch { /* Storage may be blocked. */ }
        return false;
    }
}

async function submitCrosswordForm(form) {
    const topic = form.elements.user_input;
    topic.value = topic.value.trim();
    if (!topic.value) { topic.focus(); return; }
    const container = document.getElementById("crossword-container");
    const loading = document.getElementById("loading-state");
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    document.body.classList.add("is-generating");
    container.setAttribute("aria-busy", "true");
    loading.hidden = false;
    currentPlayer?.destroy();
    currentPlayer = null;
    container.replaceChildren();
    updatePageState();
    window.scrollTo({ top: 0, behavior: "instant" });
    try {
        const response = await fetch(form.action, {
            method: "POST",
            body: new FormData(form),
            headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        // Our error responses contain a rendered message and a correlation header.
        if (!response.ok && !response.headers.has("X-Crossword-Generation-ID")) {
            throw new Error("Generation request failed");
        }
        container.innerHTML = await response.text();
        initializePuzzle();
        document.getElementById("puzzle-title")?.focus({ preventScroll: true });
    } catch {
        const error = document.createElement("div");
        error.className = "generation-error";
        error.setAttribute("role", "alert");
        const heading = document.createElement("h2");
        heading.textContent = "We couldn’t connect to your puzzle.";
        const explanation = document.createElement("p");
        explanation.textContent = "Please check your connection and try again. Your topic is still here.";
        error.append(heading, explanation);
        container.replaceChildren(error);
    } finally {
        loading.hidden = true;
        submit.disabled = false;
        container.removeAttribute("aria-busy");
        document.body.classList.remove("is-generating");
        updatePageState();
    }
}

function showCompletionAnimation() {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return () => {};

    const overlay = document.createElement("div");
    overlay.className = "completion-confetti";
    overlay.setAttribute("aria-hidden", "true");
    document.body.append(overlay);

    const colors = ["#356653", "#86a878", "#d1aa57", "#e5cf97", "#81a8aa"];
    const animations = [];
    for (let i = 0; i < 72; i++) {
        const piece = document.createElement("i");
        const fromLeft = i % 2 === 0;
        piece.style.left = fromLeft ? "15%" : "85%";
        piece.style.top = "70%";
        piece.style.backgroundColor = colors[i % colors.length];
        overlay.append(piece);
        const drift = (120 + Math.random() * window.innerWidth * .35) * (fromLeft ? 1 : -1);
        const rise = -(window.innerHeight * (.45 + Math.random() * .3));
        const rotation = 360 + Math.random() * 720;
        animations.push(piece.animate([
            { transform: "translate3d(0, 0, 0) rotate(0deg)", opacity: 0 },
            { transform: `translate3d(${drift * .6}px, ${rise}px, 0) rotate(${rotation * .4}deg)`, opacity: 1, offset: .4 },
            { transform: `translate3d(${drift}px, ${window.innerHeight * .4}px, 0) rotate(${rotation}deg)`, opacity: 0 },
        ], { duration: 2000 + Math.random() * 800, delay: Math.random() * 200, easing: "ease-out", fill: "both" }));
    }

    const cleanup = () => {
        animations.forEach(animation => animation.cancel());
        overlay.remove();
    };
    Promise.allSettled(animations.map(animation => animation.finished)).then(cleanup);
    return cleanup;
}

class CrosswordPlayer {
    constructor() {
        this.abort = new AbortController();
        this.inputs = Array.from(document.querySelectorAll(".crossword-input"));
        // Reopening an already completed puzzle should not repeat the celebration.
        this.hasCelebrated = this.inputs.length > 0 && this.inputs.every(input => input.value.toUpperCase() === input.dataset.answer.toUpperCase());
        this.stopCelebration = null;
        this.table = document.querySelector(".crossword-table");
        this.viewport = document.querySelector(".grid-viewport");
        this.autoButton = document.getElementById("auto-check-btn");
        this.autoCheck = this.autoButton.classList.contains("is-on");
        this.direction = "across";
        this.selectedInput = null;
        this.revealed = false;
        this.words = { across: new Map(), down: new Map() };
        const on = (element, type, handler) => element.addEventListener(type, handler, { signal: this.abort.signal });

        this.inputs.forEach(input => {
            for (const direction of ["across", "down"]) {
                const number = input.dataset[direction + "Number"];
                if (number) {
                    if (!this.words[direction].has(number)) this.words[direction].set(number, []);
                    this.words[direction].get(number).push(input);
                }
            }
            on(input, "focus", () => {
                this.selectCell(input);
                input.select();
            });
            on(input, "click", () => input.select());
            on(input, "input", () => {
                input.value = input.value.toUpperCase().replace(/\s/g, "").slice(-1);
                this.onChange();
                if (input.value) this.moveWithinWord(input, 1);
            });
            on(input, "keydown", event => this.onKeyDown(event, input));
            on(input.closest("td"), "mouseenter", () => this.highlight(input, true));
            on(input.closest("td"), "mouseleave", () => this.highlight(input, false));
        });

        document.querySelectorAll(".clue-item").forEach(clue => {
            const direction = clue.dataset.direction;
            const number = clue.dataset.clueNumber;
            on(clue, "click", () => {
                const word = this.words[direction].get(number);
                if (!word?.length) return;
                this.direction = direction;
                const input = word.find(cell => !cell.value) || word[0];
                this.selectCell(input, direction);
                input.focus({ preventScroll: true });
                this.revealCell(input);
                // Keep both the selected square and its clue in view on narrow screens.
                if (this.viewport.getBoundingClientRect().bottom < 0) {
                    this.viewport.scrollIntoView({ block: "center", behavior: "instant" });
                }
            });
            on(clue, "mouseenter", () => this.highlightWord(direction, number, true));
            on(clue, "mouseleave", () => this.highlightWord(direction, number, false));
        });
        on(this.autoButton, "click", () => {
            this.autoCheck = !this.autoCheck;
            this.update();
        });
        this.resizeObserver = new ResizeObserver(() => this.fitGrid());
        this.resizeObserver.observe(this.viewport);
        this.fitGrid();
        const firstClue = document.querySelector(".clue-item");
        if (firstClue) {
            const direction = firstClue.dataset.direction;
            const firstInput = this.words[direction].get(firstClue.dataset.clueNumber)?.[0];
            if (firstInput) {
                this.selectCell(firstInput, direction);
                this.revealCell(firstInput);
            }
        }
        this.update();
    }

    destroy() {
        this.abort.abort();
        this.resizeObserver.disconnect();
        this.stopCelebration?.();
    }

    fitGrid() {
        const style = getComputedStyle(this.viewport);
        const available = this.viewport.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 2;
        const columns = this.table.rows[0]?.cells.length || 1;
        const size = Math.max(32, Math.min(72, Math.floor(available / columns)));
        this.table.style.setProperty("--cell-size", size + "px");
        if (this.selectedInput) this.revealCell(this.selectedInput);
    }

    selectCell(input, direction = this.direction) {
        if (!input.dataset[direction + "Number"]) direction = direction === "across" ? "down" : "across";
        this.direction = direction;
        this.selectedInput = input;
        const number = input.dataset[direction + "Number"];
        document.querySelectorAll(".selected-word, .selected-clue").forEach(el => el.classList.remove("selected-word", "selected-clue"));
        document.querySelectorAll(".clue-button[aria-current]").forEach(el => el.removeAttribute("aria-current"));
        (this.words[direction].get(number) || []).forEach(cell => cell.closest("td").classList.add("selected-word"));
        const clue = document.querySelector('.clue-item[data-direction="' + direction + '"][data-clue-number="' + number + '"]');
        if (clue) {
            clue.classList.add("selected-clue");
            clue.querySelector("button").setAttribute("aria-current", "true");
            document.getElementById("active-clue-number").textContent = number + (direction === "across" ? " →" : " ↓");
            document.getElementById("active-clue-text").textContent = clue.querySelector(".clue-text").textContent;
        }
    }

    revealCell(input) {
        const square = input.getBoundingClientRect();
        const viewport = this.viewport.getBoundingClientRect();
        this.viewport.scrollTo({
            top: this.viewport.scrollTop + square.top - viewport.top - this.viewport.clientHeight / 2,
            left: this.viewport.scrollLeft + square.left - viewport.left - this.viewport.clientWidth / 2,
            behavior: "instant",
        });
    }

    highlight(input, value) {
        const direction = input.dataset[this.direction + "Number"] ? this.direction : (this.direction === "across" ? "down" : "across");
        this.highlightWord(direction, input.dataset[direction + "Number"], value);
    }

    highlightWord(direction, number, value) {
        (this.words[direction].get(number) || []).forEach(input => input.closest("td").classList.toggle("highlighted", value));
        document.querySelector('.clue-item[data-direction="' + direction + '"][data-clue-number="' + number + '"]')?.classList.toggle("highlighted-clue", value);
    }

    moveWithinWord(input, offset) {
        const word = this.words[this.direction].get(input.dataset[this.direction + "Number"]);
        const next = word?.[word.indexOf(input) + offset];
        if (next) next.focus();
        return next;
    }

    onKeyDown(event, input) {
        const arrows = { ArrowRight: [0, 1], ArrowLeft: [0, -1], ArrowDown: [1, 0], ArrowUp: [-1, 0] };
        if (arrows[event.key]) {
            event.preventDefault();
            const [dr, dc] = arrows[event.key];
            const td = input.closest("td");
            let r = td.parentElement.rowIndex + dr;
            let c = td.cellIndex + dc;
            const direction = dr ? "down" : "across";
            this.selectCell(input, direction);
            while (r >= 0 && r < this.table.rows.length && c >= 0 && c < this.table.rows[r].cells.length) {
                const next = this.table.rows[r].cells[c].querySelector("input");
                if (next) { this.direction = direction; next.focus(); break; }
                r += dr;
                c += dc;
            }
        } else if (event.key === " ") {
            event.preventDefault();
            this.selectCell(input, this.direction === "across" ? "down" : "across");
        } else if (event.key === "Backspace" && !input.value) {
            event.preventDefault();
            const previous = this.moveWithinWord(input, -1);
            if (previous) { previous.value = ""; this.onChange(); }
        }
    }

    onChange() {
        crosswordSaved = savedSnapshot !== null && JSON.stringify(buildProgressGrid()) === savedSnapshot;
        this.update();
    }

    update() {
        this.autoButton.classList.toggle("is-on", this.autoCheck);
        this.autoButton.setAttribute("aria-pressed", String(this.autoCheck));
        let filled = 0;
        let correct = 0;
        for (const input of this.inputs) {
            const hasValue = !!input.value;
            const isCorrect = input.value.toUpperCase() === input.dataset.answer.toUpperCase();
            if (hasValue) filled++;
            if (isCorrect) correct++;
            input.classList.toggle("is-incorrect", this.autoCheck && hasValue && !isCorrect);
            input.classList.toggle("is-correct", this.autoCheck && hasValue && isCorrect);
            if (this.autoCheck && hasValue && !isCorrect) input.setAttribute("aria-invalid", "true");
            else input.removeAttribute("aria-invalid");
        }
        const complete = this.inputs.length > 0 && correct === this.inputs.length;
        const progress = document.getElementById("puzzle-progress");
        progress.textContent = complete ? (this.revealed ? "Solution revealed" : "Puzzle complete") :
            filled ? Math.round(filled / this.inputs.length * 100) + "% filled · " + filled + " of " + this.inputs.length + " squares" : "Ready when you are";
        const notice = document.getElementById("puzzle-complete");
        notice.hidden = !complete;
        notice.textContent = this.revealed ? "The full solution, every word in its place." : "Beautifully done. Every word in its place.";
        if (complete && !this.hasCelebrated) {
            this.hasCelebrated = true;
            this.stopCelebration = showCompletionAnimation();
        }
        const saveButton = document.getElementById("save-crossword-btn");
        if (saveButton && !saveButton.disabled) saveButton.textContent = crosswordSaved ? "Progress saved ✓" : "Save progress";
    }

    reveal() {
        this.revealed = true;
        this.inputs.forEach(input => { input.value = input.dataset.answer.toUpperCase(); });
        this.onChange();
    }
}

function initializePuzzle(restored = false) {
    currentPlayer?.destroy();
    currentPlayer = null;
    currentSavedCrosswordId = readJson("saved-crossword-id");
    crosswordSaved = !!currentSavedCrosswordId;
    if (!getCrosswordDataFromDom()) { updatePageState(); return; }
    if (!restored) applyProgressGrid(readJson("progress-grid-data", []));
    savedSnapshot = crosswordSaved ? JSON.stringify(buildProgressGrid()) : null;
    currentPlayer = new CrosswordPlayer();
    updatePageState();
}

function getCookie(name) {
    const cookie = document.cookie.split(";").map(part => part.trim()).find(part => part.startsWith(name + "="));
    return cookie ? decodeURIComponent(cookie.slice(name.length + 1)) : "";
}

async function saveCrosswordToServer() {
    const button = document.getElementById("save-crossword-btn");
    const data = getCrosswordDataFromDom();
    if (!button || !data) return false;
    if (button.disabled) return false;
    const progressGrid = buildProgressGrid();
    button.disabled = true;
    button.textContent = "Saving…";
    try {
        const response = await fetch(button.dataset.saveUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken"), "X-Requested-With": "XMLHttpRequest" },
            body: JSON.stringify({
                category: data.category,
                solution_grid: data.solutionGrid,
                progress_grid: progressGrid,
                across_clues: data.acrossClues,
                down_clues: data.downClues,
                saved_crossword_id: currentSavedCrosswordId,
            }),
        });
        if (!response.ok) throw new Error("Save failed");
        const json = await response.json();
        if (!json.success) throw new Error("Save failed");
        currentSavedCrosswordId = json.id;
        savedSnapshot = JSON.stringify(progressGrid);
        crosswordSaved = JSON.stringify(buildProgressGrid()) === savedSnapshot;
        showToast("Your place is saved. Come back anytime.");
        return true;
    } catch {
        showToast("We couldn’t save your progress. Please try again.");
        return false;
    } finally {
        button.disabled = false;
        currentPlayer?.update();
    }
}

function showToast(message) {
    const toast = document.getElementById("save-toast");
    clearTimeout(toastTimer);
    toast.textContent = message;
    toast.classList.add("save-toast--visible");
    toastTimer = setTimeout(() => toast.classList.remove("save-toast--visible"), 4000);
}

function openModal(id, action = null) {
    const modal = document.getElementById(id);
    if (!modal) return;
    modalTrigger = document.activeElement;
    activeModal = modal;
    pendingAction = action;
    modal.hidden = false;
    document.body.classList.add("modal-open");
    document.querySelectorAll(".site-header, .site-main, .site-footer").forEach(el => { el.inert = true; });
    (modal.querySelector(".modal-actions .button-secondary") || modal.querySelector(".modal-actions button"))?.focus();
}

function closeModal() {
    if (!activeModal) return;
    activeModal.hidden = true;
    activeModal = null;
    pendingAction = null;
    document.body.classList.remove("modal-open");
    document.querySelectorAll(".site-header, .site-main, .site-footer").forEach(el => { el.inert = false; });
    if (modalTrigger?.isConnected) modalTrigger.focus({ preventScroll: true });
    modalTrigger = null;
}

function confirmPendingAction() {
    const action = pendingAction;
    closeModal();
    action?.();
}

function guardNavigation(action) {
    if (!getCrosswordDataFromDom()) { action(); return; }
    if (document.body.dataset.authenticated === "true") {
        if (!crosswordSaved) { openModal("unsaved-crossword-modal", action); return; }
    } else {
        openModal("progress-lost-modal", action);
        return;
    }
    action();
}

document.addEventListener("click", async event => {
    const target = event.target.closest("button, a");
    if (!target) return;
    if (target.matches("#login-link, [data-save-login]")) {
        savePuzzleStateToLocalStorage();
    } else if (target.id === "reveal-solution-btn") {
        openModal("reveal-confirm-modal");
    } else if (target.id === "reveal-modal-confirm-btn") {
        closeModal();
        currentPlayer?.reveal();
    } else if (target.id === "save-crossword-btn") {
        await saveCrosswordToServer();
    } else if (target.matches("#progress-lost-confirm-btn, #modal-continue-btn")) {
        confirmPendingAction();
    } else if (target.id === "modal-save-btn") {
        target.disabled = true;
        const saved = await saveCrosswordToServer();
        target.disabled = false;
        if (saved) confirmPendingAction();
    } else if (target.matches(".modal-close, #info-modal-ok-btn, #progress-lost-cancel-btn, #reveal-modal-cancel-btn")) {
        closeModal();
    } else if (target.matches("#play-link, #saved-crosswords-link, [data-home-link], [data-leave-link]")) {
        if (getCrosswordDataFromDom()) {
            event.preventDefault();
            guardNavigation(() => { window.location.href = target.href; });
        }
    }
});

document.addEventListener("click", event => {
    if (event.target === activeModal) closeModal();
});

document.addEventListener("keydown", event => {
    if (!activeModal) return;
    if (event.key === "Escape") { event.preventDefault(); closeModal(); }
    if (event.key === "Tab") {
        const elements = Array.from(activeModal.querySelectorAll("button:not([disabled]), a[href]"));
        const first = elements[0];
        const last = elements[elements.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
});

document.addEventListener("DOMContentLoaded", () => {
    const restored = restoreFromLocalStorageIfPresent();
    initializePuzzle(restored);
    const form = document.getElementById("crosswordForm");
    form?.addEventListener("submit", event => {
        event.preventDefault();
        guardNavigation(() => submitCrosswordForm(form));
    });
});
