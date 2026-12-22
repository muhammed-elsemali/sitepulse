// Runs before the page is shown: marks that JavaScript works, so the CSS can
// hide elements that landing.js reveals on scroll. It is a file and not an
// inline script, so the Content-Security-Policy can forbid inline scripts.
document.documentElement.classList.replace("no-js", "js");
