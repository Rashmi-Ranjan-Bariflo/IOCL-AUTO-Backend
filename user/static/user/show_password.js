document.addEventListener("DOMContentLoaded", () => {
    for (const input of document.querySelectorAll('input[type="password"][name="password1"], input[type="password"][name="password2"]')) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "button";
        button.textContent = "Show password";
        button.setAttribute("aria-controls", input.id);
        button.addEventListener("click", () => {
            const show = input.type === "password";
            input.type = show ? "text" : "password";
            button.textContent = show ? "Hide password" : "Show password";
        });
        input.after(button);
    }
});
