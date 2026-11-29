const next = new URLSearchParams(location.search).get("next");
document.getElementById("f").onsubmit = async e => {
  e.preventDefault();
  const res = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password: document.getElementById("p").value }) });
  if (res.ok) location.href = ["/", "/analytics", "/tech", "/guest"].includes(next) ? next : "/";
  else document.getElementById("e").textContent = (await res.json()).detail || "Login failed";
};
