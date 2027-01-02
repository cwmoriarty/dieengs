try {
  const saved = localStorage.getItem("dieengs-color-scheme");
  if (saved === "light" || saved === "dark") {
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = saved;
  }
} catch {
  // Ignore storage errors in private browsing
}
