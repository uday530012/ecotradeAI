const marketRatesPerKg = {
  Plastic: 30,
  Paper: 18,
  Metal: 90,
  Glass: 12,
  "E-Waste": 150
};

const materialColors = {
  Plastic: "#22c55e",
  Paper: "#eab308",
  Metal: "#38bdf8",
  Glass: "#a855f7",
  "E-Waste": "#f97316"
};

let listings = [];
let cart = [];
let currentFilter = "All";
let webcamStream = null;
let autoScanInterval = null;
let isScanning = false;
let activeMode = "upload";

let latestScannedImageBlob = null;
let latestScannedFilename = "ecotrade_scan.jpg";

let userCoords = { lat: 17.7231, lng: 83.3013 };
let sellerCoords = { lat: 17.7231, lng: 83.3013 };

const map = L.map("map").setView([userCoords.lat, userCoords.lng], 12);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution: "© OpenStreetMap"
}).addTo(map);

let markersLayer = L.layerGroup().addTo(map);
let userMarker = null;
let activeRouteLayer = null;

// --- 1. REAL-TIME BOUNDING BOX & LIVE AUTO-SCAN ENGINE ---
async function switchCaptureMode(mode) {
  activeMode = mode;
  const uploadArea = document.getElementById("upload-area");
  const webcamArea = document.getElementById("webcam-area");
  const tabUpload = document.getElementById("tab-upload");
  const tabWebcam = document.getElementById("tab-webcam");

  if (mode === "webcam") {
    tabWebcam.classList.add("active");
    tabUpload.classList.remove("active");
    uploadArea.classList.add("hidden");
    webcamArea.classList.remove("hidden");
    await startWebcam();
  } else {
    tabUpload.classList.add("active");
    tabWebcam.classList.remove("active");
    webcamArea.classList.add("hidden");
    uploadArea.classList.remove("hidden");
    stopWebcam();
  }
}

async function startWebcam() {
  try {
    webcamStream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: "environment" },
      audio: false
    });
    document.getElementById("webcam-video").srcObject = webcamStream;
  } catch (err) {
    alert("Could not access camera: " + err.message);
    switchCaptureMode("upload");
  }
}

function stopWebcam() {
  if (autoScanInterval) {
    clearInterval(autoScanInterval);
    autoScanInterval = null;
    const btn = document.getElementById("auto-scan-btn");
    btn.textContent = "🔄 Start Live Auto-Scan";
    btn.classList.remove("active-scan");
  }
  if (webcamStream) {
    webcamStream.getTracks().forEach(track => track.stop());
    webcamStream = null;
  }
}

function toggleAutoScan() {
  const btn = document.getElementById("auto-scan-btn");
  if (autoScanInterval) {
    clearInterval(autoScanInterval);
    autoScanInterval = null;
    btn.textContent = "🔄 Start Live Auto-Scan";
    btn.classList.remove("active-scan");
  } else {
    btn.textContent = "⏸ Pause Live Auto-Scan";
    btn.classList.add("active-scan");
    captureAndAnalyzeWebcam();
    autoScanInterval = setInterval(() => {
      if (!isScanning && webcamStream) {
        captureAndAnalyzeWebcam();
      }
    }, 3500);
  }
}

function captureAndAnalyzeWebcam() {
  const video = document.getElementById("webcam-video");
  const canvas = document.getElementById("webcam-capture-canvas");
  if (!video.videoWidth || isScanning) return;

  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  canvas.getContext("2d").drawImage(video, 0, 0);

  canvas.toBlob(async (blob) => {
    if (!blob) return;
    latestScannedImageBlob = blob;
    latestScannedFilename = "live-webcam-scan.jpg";
    await sendImageToGemini(blob, latestScannedFilename, "webcam-overlay");
  }, "image/jpeg", 0.85);
}

async function handleFileUpload(event) {
  const file = event.target.files[0];
  if (!file) return;

  latestScannedImageBlob = file;
  latestScannedFilename = file.name;

  const wrapper = document.getElementById("upload-wrapper");
  const preview = document.getElementById("preview-img");
  preview.src = URL.createObjectURL(file);
  wrapper.hidden = false;
  document.getElementById("upload-prompt").textContent = file.name;

  await sendImageToGemini(file, file.name, "upload-overlay");
}

async function sendImageToGemini(imageBlob, filename, overlayCanvasId) {
  if (isScanning) return;
  isScanning = true;
  const loader = document.getElementById("ai-loader");
  loader.classList.remove("hidden");

  const formData = new FormData();
  formData.append("image", imageBlob, filename);

  try {
    const res = await fetch("/api/analyze-waste", { method: "POST", body: formData });
    if (!res.ok) {
      const err = await res.json();
      throw new Error(err.detail || "AI Vision failed");
    }

    const data = await res.json();

    document.getElementById("item-title").value =
      data.bundle_title || data.item_title || `Recyclable ${data.primary_material} Lot`;
    document.getElementById("material-type").value = data.primary_material;
    document.getElementById("material-weight").value = data.total_weight_kg;
    document.getElementById("ai-notes").value = `${data.quality_grade} • ${data.recyclability_notes}`;
    document.getElementById("market-price").textContent = `₹${data.market_price}`;
    document.getElementById("discount-label").textContent = `AI EcoTrade Price (${data.discount_percent}% OFF):`;
    document.getElementById("predicted-price").textContent = `₹${data.eco_price}`;

    drawBoundingBoxes(overlayCanvasId, data.detected_items);
    renderDetectedBreakdown(data);
  } catch (error) {
    if (!autoScanInterval) alert("AI Error: " + error.message);
  } finally {
    isScanning = false;
    loader.classList.add("hidden");
  }
}

function drawBoundingBoxes(canvasId, items) {
  const canvas = document.getElementById(canvasId);
  const parent = canvas.parentElement;
  canvas.width = parent.clientWidth || 400;
  canvas.height = parent.clientHeight || 280;

  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  if (!items || items.length === 0) return;

  items.forEach((item) => {
    if (!item.box_2d || item.box_2d.length < 4) return;
    const [ymin, xmin, ymax, xmax] = item.box_2d;
    const x = (xmin / 1000) * canvas.width;
    const y = (ymin / 1000) * canvas.height;
    const w = ((xmax - xmin) / 1000) * canvas.width;
    const h = ((ymax - ymin) / 1000) * canvas.height;

    const color = materialColors[item.material_type] || "#22c55e";

    ctx.strokeStyle = color;
    ctx.lineWidth = 3;
    ctx.strokeRect(x, y, w, h);

    const tag = `${item.label} (${item.estimated_weight_kg}kg)`;
    ctx.font = "bold 12px sans-serif";
    const textWidth = ctx.measureText(tag).width + 10;
    const labelY = y > 22 ? y - 20 : y + 2;

    ctx.fillStyle = color;
    ctx.fillRect(x, labelY, textWidth, 20);
    ctx.fillStyle = "#052e16";
    ctx.fillText(tag, x + 5, labelY + 14);
  });
}

function renderDetectedBreakdown(data) {
  const box = document.getElementById("detected-breakdown");
  const list = document.getElementById("detected-items-list");
  const countEl = document.getElementById("detected-count");
  const gradeBadge = document.getElementById("grade-badge");

  if (!data.detected_items || data.detected_items.length === 0) {
    box.classList.add("hidden");
    return;
  }

  box.classList.remove("hidden");
  countEl.textContent = data.detected_items.length;
  gradeBadge.textContent = data.quality_grade;

  list.innerHTML = "";
  data.detected_items.forEach((item) => {
    const li = document.createElement("li");
    li.innerHTML = `
      <span><strong>${item.label}</strong> (${item.material_type})</span>
      <span>${item.estimated_weight_kg} kg</span>
    `;
    list.appendChild(li);
  });
}

function recalculatePrice() {
  const material = document.getElementById("material-type").value;
  const weight = parseFloat(document.getElementById("material-weight").value) || 0.5;
  const marketTotal = Math.max(10, Math.round(marketRatesPerKg[material] * weight));
  const ecoTotal = Math.max(5, Math.round(marketTotal * 0.5));

  document.getElementById("market-price").textContent = `₹${marketTotal}`;
  document.getElementById("predicted-price").textContent = `₹${ecoTotal}`;
}

// --- 2. SEND EMAIL DETAILS + ATTACHED SCANNED PHOTO ---
async function sendDetailsToCustomer() {
  const emailInput = document.getElementById("customer-email");
  const statusEl = document.getElementById("email-status");
  const btn = document.getElementById("send-email-btn");
  const recipient = emailInput.value.trim();

  if (!recipient || !recipient.includes("@")) {
    alert("Please enter a valid customer email address.");
    return;
  }

  const formData = new FormData();
  formData.append("recipient_email", recipient);
  formData.append("title", document.getElementById("item-title").value.trim() || "Recyclable Waste Lot");
  formData.append("material", document.getElementById("material-type").value);
  formData.append("weight", document.getElementById("material-weight").value || "1");
  formData.append("notes", document.getElementById("ai-notes").value.trim());
  formData.append("seller", document.getElementById("seller-info").value.trim() || "EcoTrade Seller");
  formData.append("market_price", document.getElementById("market-price").textContent);
  formData.append("eco_price", document.getElementById("predicted-price").textContent);
  formData.append("lat", sellerCoords.lat);
  formData.append("lng", sellerCoords.lng);

  if (latestScannedImageBlob) {
    formData.append("image", latestScannedImageBlob, latestScannedFilename);
  }

  btn.disabled = true;
  btn.textContent = "⏳ Sending...";
  statusEl.textContent = "";

  try {
    const res = await fetch("/api/send-email", {
      method: "POST",
      body: formData
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.detail || "Email failed");

    statusEl.style.color = "#15803d";
    statusEl.textContent = result.attached_photo
      ? `✅ Quote, GPS map link & scanned photo sent to ${recipient}!`
      : `✅ Quote & GPS map link sent to ${recipient}!`;
  } catch (err) {
    statusEl.style.color = "#dc2626";
    statusEl.textContent = `⚠️ ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "✉️ Send Photo & Quote";
  }
}

// --- 3. GPS & HAVERSINE DISTANCE ---
function detectSellerGPS() {
  const status = document.getElementById("gps-status");
  if (!navigator.geolocation) {
    status.textContent = "Geolocation is not supported by your browser.";
    return;
  }
  status.textContent = "📡 Fetching exact GPS coordinates...";
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      sellerCoords = { lat: pos.coords.latitude, lng: pos.coords.longitude };
      status.textContent = `✅ Seller GPS pinned: ${sellerCoords.lat.toFixed(4)}, ${sellerCoords.lng.toFixed(4)}`;
    },
    (err) => {
      status.textContent = "⚠️ Location blocked (" + err.message + "). Using default pin.";
    }
  );
}

function locateBuyer() {
  if (!navigator.geolocation) {
    alert("Geolocation not supported.");
    return;
  }
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      userCoords = { lat: pos.coords.latitude, lng: pos.coords.longitude };
      map.setView([userCoords.lat, userCoords.lng], 13);
      renderAll();
    },
    () => alert("Please allow location access to set your pickup origin.")
  );
}

function getDistanceKm(lat1, lon1, lat2, lon2) {
  const R = 6371;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos((lat1 * Math.PI) / 180) *
      Math.cos((lat2 * Math.PI) / 180) *
      Math.sin(dLon / 2) *
      Math.sin(dLon / 2);
  return R * (2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a)));
}

// --- 4. TURN-BY-TURN PICKUP ROUTING ---
async function startPickupNavigation(listingId) {
  const item = listings.find(i => i.id === listingId);
  if (!item) return;

  document.getElementById("nearby-map").scrollIntoView({ behavior: "smooth" });
  const url = `https://router.project-osrm.org/route/v1/driving/${userCoords.lng},${userCoords.lat};${item.lng},${item.lat}?overview=full&geometries=geojson&steps=true`;

  try {
    const res = await fetch(url);
    const data = await res.json();
    if (data.code !== "Ok" || !data.routes.length) {
      alert("Could not calculate a driving route between these coordinates.");
      return;
    }

    const route = data.routes[0];
    const roadKm = (route.distance / 1000).toFixed(1);
    const durationMin = Math.max(1, Math.round(route.duration / 60));

    if (activeRouteLayer) map.removeLayer(activeRouteLayer);
    activeRouteLayer = L.geoJSON(route.geometry, {
      style: { color: "#16a34a", weight: 6, opacity: 0.85 }
    }).addTo(map);

    map.fitBounds(activeRouteLayer.getBounds(), { padding: [40, 40] });

    const layout = document.querySelector(".map-layout");
    const panel = document.getElementById("directions-panel");
    const stepsList = document.getElementById("directions-steps");

    layout.classList.add("with-directions");
    panel.classList.remove("hidden");
    document.getElementById("clear-route-btn").classList.remove("hidden");
    setTimeout(() => map.invalidateSize(), 200);

    document.getElementById("route-target-title").textContent = `${item.title} (${item.seller})`;
    document.getElementById("route-summary").textContent = `🚗 ${roadKm} km • ~${durationMin} min pickup drive`;
    document.getElementById("external-gmaps-link").href =
      `https://www.google.com/maps/dir/?api=1&origin=${userCoords.lat},${userCoords.lng}&destination=${item.lat},${item.lng}&travelmode=driving`;

    stepsList.innerHTML = "";
    route.legs[0].steps.forEach((step) => {
      const instruction = formatTurnInstruction(step);
      const stepDist = step.distance >= 1000
        ? `${(step.distance / 1000).toFixed(1)} km`
        : `${Math.round(step.distance)} m`;

      const li = document.createElement("li");
      li.innerHTML = `<span class="step-text">${instruction}</span><span class="step-dist">${stepDist}</span>`;
      stepsList.appendChild(li);
    });
  } catch (err) {
    alert("Routing service error: " + err.message);
  }
}

function formatTurnInstruction(step) {
  const m = step.maneuver;
  const road = step.name ? ` onto <strong>${step.name}</strong>` : "";
  const modifier = m.modifier ? m.modifier.replace("-", " ") : "";

  if (m.type === "depart") return `Start pickup trip${road}`;
  if (m.type === "arrive") return `🎯 <strong>Arrive at seller pickup point</strong>`;
  if (m.type === "roundabout") return `Enter roundabout and take exit ${m.exit || 1}${road}`;
  if (m.type === "turn") return `Turn <strong>${modifier}</strong>${road}`;
  if (m.type === "new name" || m.type === "continue") return `Continue ${modifier}${road}`;
  return `${m.type} ${modifier}${road}`.trim();
}

function clearRoute() {
  if (activeRouteLayer) {
    map.removeLayer(activeRouteLayer);
    activeRouteLayer = null;
  }
  document.querySelector(".map-layout").classList.remove("with-directions");
  document.getElementById("directions-panel").classList.add("hidden");
  document.getElementById("clear-route-btn").classList.add("hidden");
  setTimeout(() => map.invalidateSize(), 200);
}

// --- 5. DATABASE, MARKETPLACE & ENVIRONMENTAL IMPACT DASHBOARD ---
async function publishListing() {
  const title = document.getElementById("item-title").value.trim() || "Recyclable Material Lot";
  const material = document.getElementById("material-type").value;
  const weight = parseFloat(document.getElementById("material-weight").value);
  const notes = document.getElementById("ai-notes").value.trim();
  const seller = document.getElementById("seller-info").value.trim() || "Local Household";

  if (!weight || weight <= 0) {
    alert("Please enter a valid weight.");
    return;
  }

  const formData = new FormData();
  formData.append("title", title);
  formData.append("material", material);
  formData.append("weight", weight);
  formData.append("seller", seller);
  formData.append("notes", notes);
  formData.append("lat", sellerCoords.lat);
  formData.append("lng", sellerCoords.lng);

  const res = await fetch("/api/listings", { method: "POST", body: formData });
  if (res.ok) {
    stopWebcam();
    await loadListings();
    document.getElementById("nearby-map").scrollIntoView({ behavior: "smooth" });
  }
}

async function loadListings() {
  const res = await fetch("/api/listings");
  listings = await res.json();
  renderAll();
}
async function loadCommunityConfig() {
  try {
    const res = await fetch("/api/community-config");
    if (!res.ok) return;
    const data = await res.json();
    if (data.whatsapp_url) {
      ["hero-whatsapp-btn", "floating-whatsapp-btn", "footer-whatsapp-link"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.href = data.whatsapp_url;
      });
    }
  } catch (err) {
    console.error("Could not load WhatsApp community link:", err);
  }
}

loadCommunityConfig();

async function loadImpactDashboard() {
  try {
    const res = await fetch("/api/impact");
    const data = await res.json();

    const totalKgEl = document.getElementById("impact-total-kg");
    if (!totalKgEl) return;

    totalKgEl.textContent = `${data.total_kg} kg`;
    document.getElementById("impact-total-co2").textContent = `${data.total_co2_kg} kg`;
    document.getElementById("impact-trees").textContent = `${data.trees_equivalent}`;
    document.getElementById("impact-orders").textContent = `${data.total_orders}`;

    const barsContainer = document.getElementById("impact-bars");
    barsContainer.innerHTML = "";
    const maxCo2 = Math.max(1, ...data.by_material.map(m => m.co2_kg));

    data.by_material.forEach(item => {
      const pct = Math.round((item.co2_kg / maxCo2) * 100);
      const color = materialColors[item.material] || "#16a34a";
      barsContainer.innerHTML += `
        <div class="impact-bar-row">
          <div class="impact-bar-header">
            <span>${item.material} (${item.kg.toFixed(1)} kg recycled)</span>
            <span>${item.co2_kg.toFixed(1)} kg CO₂ saved</span>
          </div>
          <div class="impact-bar-track">
            <div class="impact-bar-fill" style="width:${pct}%; background:${color};"></div>
          </div>
        </div>
      `;
    });

    const recentList = document.getElementById("recent-impact-list");
    recentList.innerHTML = "";
    data.recent_orders.forEach(order => {
      recentList.innerHTML += `
        <li>
          <span><strong>${order.title}</strong> (${order.weight} kg)</span>
          <span style="color:#15803d; font-weight:700;">-${order.co2_saved_kg} kg CO₂</span>
        </li>
      `;
    });
  } catch (err) {
    console.error("Failed to load impact metrics:", err);
  }
}

function renderAll() {
  const maxRadius = parseFloat(document.getElementById("radius-filter").value);
  const enriched = listings
    .map(item => ({
      ...item,
      distanceKm: getDistanceKm(userCoords.lat, userCoords.lng, item.lat, item.lng)
    }))
    .filter(item => item.distanceKm <= maxRadius)
    .sort((a, b) => a.distanceKm - b.distanceKm);

  renderMap(enriched);
  renderMarketplace(enriched);
}

function renderMap(items) {
  markersLayer.clearLayers();
  if (userMarker) map.removeLayer(userMarker);
  userMarker = L.circleMarker([userCoords.lat, userCoords.lng], {
    radius: 9, color: "#0284c7", fillColor: "#38bdf8", fillOpacity: 0.9
  }).addTo(map).bindPopup("<strong>📍 Your Pickup Origin</strong>");

  items.forEach(item => {
    const marker = L.marker([item.lat, item.lng]).addTo(markersLayer);
    marker.bindPopup(`
      <strong>${item.title}</strong><br/>
      Category: ${item.material} (${item.weight} kg)<br/>
      Price: <b>₹${item.eco_price}</b><br/>
      Distance: <b>${item.distanceKm.toFixed(1)} km</b><br/>
      <div style="display:flex; gap:4px; margin-top:6px;">
        <button onclick="startPickupNavigation(${item.id})" style="padding:4px 8px; background:#0ea5e9; color:white; border:none; border-radius:4px; cursor:pointer;">🧭 Navigate</button>
        <button onclick="addToCart(${item.id})" style="padding:4px 8px; background:#16a34a; color:white; border:none; border-radius:4px; cursor:pointer;">+ Cart</button>
      </div>
    `);
  });
}

function renderMarketplace(items) {
  const grid = document.getElementById("marketplace-grid");
  grid.innerHTML = "";

  const filtered = currentFilter === "All"
    ? items
    : items.filter(item => item.material === currentFilter);

  filtered.forEach(item => {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div class="tag-row">
        <span class="item-tag">${item.material} • ${item.weight} kg</span>
        <span class="dist-tag">📍 ${item.distanceKm.toFixed(1)} km</span>
      </div>
      <h3 style="margin-top:0.8rem;">${item.title}</h3>
      <p style="color:#64748b; font-size:0.9rem;">Seller: ${item.seller}</p>
      ${item.notes ? `<p style="font-size:0.85rem; color:#15803d; margin-top:0.4rem;">💡 ${item.notes}</p>` : ""}
      <div class="item-price">
        ₹${item.eco_price} <del style="font-size:0.9rem; color:#94a3b8;">₹${item.market_price}</del>
      </div>
      <div class="card-actions">
        <button class="btn gps-btn" onclick="startPickupNavigation(${item.id})">🧭 Navigate</button>
        <button class="btn primary" onclick="addToCart(${item.id})">Buy Now</button>
      </div>
    `;
    grid.appendChild(card);
  });
}

function filterItems(category, btn) {
  currentFilter = category;
  document.querySelectorAll(".filter-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  renderAll();
}

function addToCart(id) {
  const item = listings.find(i => i.id === id);
  if (item && !cart.some(c => c.id === id)) {
    cart.push(item);
    updateCartUI();
  }
}

function updateCartUI() {
  document.getElementById("cart-count").textContent = cart.length;
  const cartContainer = document.getElementById("cart-items");
  cartContainer.innerHTML = "";

  let total = 0;
  cart.forEach((item, index) => {
    total += item.eco_price;
    cartContainer.innerHTML += `
      <div class="cart-row">
        <div>
          <strong>${item.title} (${item.weight} kg)</strong>
          <div style="font-size:0.85rem; color:#64748b;">${item.seller}</div>
        </div>
        <div>
          <strong>₹${item.eco_price}</strong>
          <button onclick="removeFromCart(${index})" style="margin-left:8px; border:none; background:none; color:red; cursor:pointer;">✖</button>
        </div>
      </div>
    `;
  });

  document.getElementById("cart-total").textContent = `₹${total}`;
}

function removeFromCart(index) {
  cart.splice(index, 1);
  updateCartUI();
}

function toggleCart() {
  document.getElementById("cart-modal").classList.toggle("hidden");
}

async function checkout() {
  if (cart.length === 0) return;
  const firstPickupId = cart[0].id;
  const ids = cart.map(item => item.id);

  await startPickupNavigation(firstPickupId);

  await fetch("/api/checkout", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(ids)
  });

  alert("🎉 Order confirmed! CO₂ savings updated and turn-by-turn route loaded.");
  cart = [];
  updateCartUI();
  toggleCart();
  await loadListings();
  await loadImpactDashboard();
}

// --- 6. EMAIL OTP AUTHENTICATION & 5-MINUTE FREE TRIAL ---
const TRIAL_DURATION_MS = 5 * 60 * 1000;
let trialInterval = null;
let pendingSignupEmail = "";

function openAuthModal(mode = "login") {
  document.getElementById("auth-modal").classList.remove("hidden");
  switchAuthTab(mode);
}

function switchAuthTab(mode) {
  const loginForm = document.getElementById("login-form");
  const signupForm = document.getElementById("signup-form");
  const otpForm = document.getElementById("otp-verify-form");
  const tabLogin = document.getElementById("auth-tab-login");
  const tabSignup = document.getElementById("auth-tab-signup");

  document.getElementById("login-error").classList.add("hidden");
  document.getElementById("signup-error").classList.add("hidden");
  document.getElementById("otp-error").classList.add("hidden");
  otpForm.classList.add("hidden");

  if (mode === "signup") {
    signupForm.classList.remove("hidden");
    loginForm.classList.add("hidden");
    tabSignup.classList.add("active");
    tabLogin.classList.remove("active");
  } else {
    loginForm.classList.remove("hidden");
    signupForm.classList.add("hidden");
    tabLogin.classList.add("active");
    tabSignup.classList.remove("active");
  }
}

function backToSignupForm() {
  document.getElementById("otp-verify-form").classList.add("hidden");
  document.getElementById("signup-form").classList.remove("hidden");
  document.getElementById("otp-error").classList.add("hidden");
}

async function requestSignupOTP(event) {
  event.preventDefault();
  const errorEl = document.getElementById("signup-error");
  const btn = document.getElementById("request-otp-btn");
  errorEl.classList.add("hidden");

  const fullName = document.getElementById("signup-name").value.trim();
  const email = document.getElementById("signup-email").value.trim();
  const role = document.getElementById("signup-role").value;
  const password = document.getElementById("signup-password").value;

  const formData = new FormData();
  formData.append("full_name", fullName);
  formData.append("email", email);
  formData.append("role", role);
  formData.append("password", password);

  btn.disabled = true;
  btn.textContent = "⏳ Verifying Email & Sending OTP...";

  try {
    const res = await fetch("/api/signup/request-otp", { method: "POST", body: formData });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Could not send verification OTP");

    pendingSignupEmail = data.email;
    document.getElementById("otp-target-email").textContent = pendingSignupEmail;
    document.getElementById("signup-form").classList.add("hidden");
    document.getElementById("otp-verify-form").classList.remove("hidden");
    document.getElementById("signup-otp-code").value = "";
    document.getElementById("signup-otp-code").focus();
  } catch (err) {
    errorEl.textContent = "⚠️ " + err.message;
    errorEl.classList.remove("hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "📩 Send Verification OTP to Email";
  }
}

async function verifySignupOTP(event) {
  event.preventDefault();
  const errorEl = document.getElementById("otp-error");
  const btn = document.getElementById("verify-otp-btn");
  errorEl.classList.add("hidden");

  const otpCode = document.getElementById("signup-otp-code").value.trim();
  const formData = new FormData();
  formData.append("email", pendingSignupEmail);
  formData.append("otp", otpCode);

  btn.disabled = true;
  btn.textContent = "⏳ Verifying OTP...";

  try {
    const res = await fetch("/api/signup/verify-otp", { method: "POST", body: formData });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "OTP verification failed");

    localStorage.setItem("ecotrade_user", JSON.stringify(data));
    localStorage.removeItem("ecotrade_trial_end");
    applyAccessGateState();
  } catch (err) {
    errorEl.textContent = "⚠️ " + err.message;
    errorEl.classList.remove("hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "✨ Verify OTP & Activate Account";
  }
}

async function submitLogin(event) {
  event.preventDefault();
  const errorEl = document.getElementById("login-error");
  errorEl.classList.add("hidden");

  const formData = new FormData();
  formData.append("email", document.getElementById("login-email").value.trim());
  formData.append("password", document.getElementById("login-password").value);

  try {
    const res = await fetch("/api/login", { method: "POST", body: formData });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Login failed");

    localStorage.setItem("ecotrade_user", JSON.stringify(data));
    localStorage.removeItem("ecotrade_trial_end");
    applyAccessGateState();
  } catch (err) {
    errorEl.textContent = "⚠️ " + err.message;
    errorEl.classList.remove("hidden");
  }
}

function logoutUser() {
  localStorage.removeItem("ecotrade_user");
  applyAccessGateState();
}

function startFiveMinuteTrial() {
  if (localStorage.getItem("ecotrade_trial_used") === "true") {
    alert("Your 5-minute free trial was already used on this browser. Please create a verified account to continue.");
    return;
  }
  const expiresAt = Date.now() + TRIAL_DURATION_MS;
  localStorage.setItem("ecotrade_trial_end", String(expiresAt));
  localStorage.setItem("ecotrade_trial_used", "true");
  applyAccessGateState();
}

function startTrialCountdown(expiresAt) {
  if (trialInterval) clearInterval(trialInterval);

  const updateTick = () => {
    const remainingMs = expiresAt - Date.now();
    if (remainingMs <= 0) {
      clearInterval(trialInterval);
      trialInterval = null;
      localStorage.removeItem("ecotrade_trial_end");
      document.getElementById("trial-banner").classList.add("hidden");
      document.getElementById("trial-expired-alert").classList.remove("hidden");
      applyAccessGateState();
      return;
    }

    const totalSec = Math.ceil(remainingMs / 1000);
    const mins = String(Math.floor(totalSec / 60)).padStart(2, "0");
    const secs = String(totalSec % 60).padStart(2, "0");
    document.getElementById("trial-timer").textContent = `${mins}:${secs}`;
  };

  updateTick();
  trialInterval = setInterval(updateTick, 1000);
}

function applyAccessGateState() {
  const userRaw = localStorage.getItem("ecotrade_user");
  const trialEnd = parseInt(localStorage.getItem("ecotrade_trial_end") || "0", 10);
  const trialUsed = localStorage.getItem("ecotrade_trial_used") === "true";

  const authModal = document.getElementById("auth-modal");
  const authButtons = document.getElementById("auth-buttons");
  const userPill = document.getElementById("user-profile-pill");
  const displayName = document.getElementById("user-display-name");
  const trialBanner = document.getElementById("trial-banner");
  const startTrialBtn = document.getElementById("start-trial-btn");
  const sellerInput = document.getElementById("seller-info");

  if (userRaw) {
    const user = JSON.parse(userRaw);
    if (trialInterval) clearInterval(trialInterval);
    document.body.classList.remove("locked-screen");
    authModal.classList.add("hidden");
    trialBanner.classList.add("hidden");
    authButtons.classList.add("hidden");
    userPill.classList.remove("hidden");
    displayName.textContent = `✅ ${user.full_name} (${user.role})`;
    if (sellerInput && !sellerInput.value.trim()) {
      sellerInput.value = `${user.full_name} (${user.role})`;
    }
    setTimeout(() => map.invalidateSize(), 200);
  } else if (trialEnd > Date.now()) {
    document.body.classList.remove("locked-screen");
    authModal.classList.add("hidden");
    trialBanner.classList.remove("hidden");
    authButtons.classList.remove("hidden");
    userPill.classList.add("hidden");
    startTrialCountdown(trialEnd);
    setTimeout(() => map.invalidateSize(), 200);
  } else {
    document.body.classList.add("locked-screen");
    authModal.classList.remove("hidden");
    trialBanner.classList.add("hidden");
    authButtons.classList.remove("hidden");
    userPill.classList.add("hidden");
    if (trialUsed) {
      startTrialBtn.disabled = true;
      startTrialBtn.textContent = "⏱️ 5-Minute Trial Used (Create Account Above)";
      startTrialBtn.style.opacity = "0.55";
    }
  }
}

// Initial Load
loadListings();
loadImpactDashboard();
applyAccessGateState();