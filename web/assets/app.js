async function loadHealth() {
  const healthEl = document.getElementById("api-health");
  const chainEl = document.getElementById("chain-value");
  const heightEl = document.getElementById("height-value");
  const updatedEl = document.getElementById("updated-value");
  const stratumEl = document.getElementById("stratum-value");

  stratumEl.textContent = `${window.location.hostname}:3333`;

  try {
    const resp = await fetch("/api/pool/healthz", {
      method: "GET",
      cache: "no-store",
      headers: { Accept: "application/json" }
    });

    if (!resp.ok) {
      throw new Error(`health check failed: ${resp.status}`);
    }

    const data = await resp.json();
    const chain = data.chain || "unknown";
    const height = data.height ?? "-";

    healthEl.textContent = "online";
    healthEl.className = "badge ok";
    chainEl.textContent = String(chain);
    heightEl.textContent = String(height);
    updatedEl.textContent = new Date().toISOString().replace("T", " ").replace("Z", " UTC");
  } catch (err) {
    healthEl.textContent = "degraded";
    healthEl.className = "badge bad";
    chainEl.textContent = "unreachable";
    heightEl.textContent = "-";
    updatedEl.textContent = new Date().toISOString().replace("T", " ").replace("Z", " UTC");
    console.error(err);
  }
}

loadHealth();
setInterval(loadHealth, 15000);
