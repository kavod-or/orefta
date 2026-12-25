const form = document.getElementById("security-key");
const button = form.querySelector("button");
const options = JSON.parse(document.getElementById("key-options").textContent);

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    try {
        const enrolling = form.dataset.enrolling === "true";
        const publicKey = enrolling
            ? PublicKeyCredential.parseCreationOptionsFromJSON(options)
            : PublicKeyCredential.parseRequestOptionsFromJSON(options);
        const credential = enrolling
            ? await navigator.credentials.create({publicKey})
            : await navigator.credentials.get({publicKey});
        form.elements.credential.value = JSON.stringify(credential);
        form.submit();
    } catch {
        document.getElementById("key-error").hidden = false;
        button.disabled = false;
    }
});
