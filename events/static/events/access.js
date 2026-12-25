const token = window.location.hash.slice(1);
if (token) {
    window.history.replaceState(null, "", window.location.pathname);
    const form = document.getElementById("access");
    form.elements.token.value = token;
    form.submit();
} else {
    document.getElementById("access-status").hidden = true;
    document.getElementById("missing-link").hidden = false;
}
