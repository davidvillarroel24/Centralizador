(function () {
  "use strict";

  document.addEventListener("centralizador-pedir-cookie", function () {
    chrome.runtime.sendMessage({ action: "getMoodleCookie" }, function (respuesta) {
      if (chrome.runtime.lastError) {
        document.dispatchEvent(new CustomEvent("centralizador-cookie-capturada", {
          detail: { ok: false, error: "No se pudo conectar con la extensión." },
        }));
        return;
      }
      if (!respuesta || !respuesta.ok) {
        document.dispatchEvent(new CustomEvent("centralizador-cookie-capturada", {
          detail: { ok: false, error: (respuesta && respuesta.error) || "No se encontró la cookie." },
        }));
        return;
      }
      document.dispatchEvent(new CustomEvent("centralizador-cookie-capturada", {
        detail: { ok: true, value: respuesta.value },
      }));
    });
  });
})();
