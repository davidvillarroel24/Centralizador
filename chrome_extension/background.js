const MOODLE_URL = "https://tecbamoodle.com";
const COOKIE_NAME = "MoodleSession";

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.action !== "getMoodleCookie") return false;

  chrome.cookies.get({ url: MOODLE_URL, name: COOKIE_NAME }, (cookie) => {
    if (chrome.runtime.lastError) {
      sendResponse({ ok: false, error: chrome.runtime.lastError.message });
      return;
    }
    if (!cookie || !cookie.value) {
      sendResponse({
        ok: false,
        error: "No se encontró la cookie MoodleSession. Iniciá sesión en Moodle en este navegador primero.",
      });
      return;
    }
    sendResponse({ ok: true, value: cookie.value });
  });

  return true;
});
