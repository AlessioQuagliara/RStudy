// Rendering KaTeX, anteprima dell'editor e autosave delle bozze. Nessuno script inline: la CSP resta 'self'.
(function () {
  "use strict";

  var DELIMITERS = [
    { left: "$$", right: "$$", display: true },
    { left: "\\[", right: "\\]", display: true },
    { left: "$", right: "$", display: false },
    { left: "\\(", right: "\\)", display: false },
  ];

  function render(element) {
    if (!element || typeof window.renderMathInElement !== "function") return;
    window.renderMathInElement(element, {
      delimiters: DELIMITERS,
      throwOnError: false,
      strict: false,
      trust: false,
    });
  }

  // Testi generati (Studio AI, percorso, quiz, esercizi, flashcard, fonti).
  document.querySelectorAll("[data-math]").forEach(render);

  // Anteprima live dell'editor: il valore è testo, KaTeX non interpreta HTML.
  document.querySelectorAll("[data-math-input]").forEach(function (input) {
    var selector = input.getAttribute("data-preview");
    var preview = selector ? document.querySelector(selector) : null;
    if (!preview) return;
    var timer;
    function update() {
      preview.textContent = input.value;
      render(preview);
    }
    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(update, 120);
    });
    update();
  });

  // Toolbar: inserisce lo snippet (già tra $...$) al cursore; $0 è il punto in cui mettere il cursore
  // o la selezione corrente.
  document.querySelectorAll("[data-insert]").forEach(function (button) {
    button.addEventListener("click", function () {
      var form = button.closest("form");
      var input = form ? form.querySelector("[data-math-input]") : null;
      if (!input) return;
      var snippet = button.getAttribute("data-insert") || "";
      var start = input.selectionStart;
      var end = input.selectionEnd;
      var selected = input.value.slice(start, end);
      var marker = snippet.indexOf("$0");
      var text = marker >= 0 ? snippet.replace("$0", selected) : snippet;
      var caret = marker >= 0 ? start + marker + selected.length : start + text.length;
      input.setRangeText(text, start, end, "end");
      input.focus();
      input.setSelectionRange(caret, caret);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  });

  // Autosave della bozza con debounce. Il token CSRF viaggia nel corpo form-urlencoded,
  // perché il controllo CSRF del server legge request.form.
  document.querySelectorAll("[data-autosave-url]").forEach(function (input) {
    var url = input.getAttribute("data-autosave-url");
    var form = input.closest("form");
    var token = form ? form.querySelector("input[name='csrf_token']") : null;
    var status = form ? form.querySelector("[data-autosave-status]") : null;
    var timer;
    var message = status ? status.textContent : "";
    var lastSaved = input.value;

    function setStatus(text, isError) {
      if (!status) return;
      status.textContent = text;
      status.classList.toggle("text-error", !!isError);
      status.classList.toggle("text-base-content/50", !isError);
    }

    function save() {
      if (input.value === lastSaved) return;
      var body = new URLSearchParams();
      body.set("csrf_token", token ? token.value : "");
      body.set("draft", input.value);
      setStatus("Salvataggio della bozza…", false);
      fetch(url, {
        method: "POST",
        body: body,
        credentials: "same-origin",
        headers: { "X-Requested-With": "fetch", Accept: "application/json" },
      })
        .then(function (response) {
          var type = response.headers.get("content-type") || "";
          if (!response.ok || type.indexOf("application/json") < 0) throw new Error("save failed");
          return response.json();
        })
        .then(function () {
          lastSaved = input.value;
          setStatus("Bozza salvata.", false);
        })
        .catch(function () {
          setStatus("Bozza non salvata: controlla la connessione e riprova.", true);
        });
    }

    if (status && message) status.textContent = message;
    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(save, 800);
    });
  });
})();
