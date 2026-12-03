const panel = document.getElementById("panel");
const kicker = document.getElementById("kicker");
const headline = document.getElementById("headline");
const detail = document.getElementById("detail");
const doors = document.getElementById("doors");
const clickButton = document.getElementById("click");

let shown = null;
let clockMark = null;
let weatherRequest = 0;

function clockParts(unixSeconds, timezone) {
  const now = new Date(unixSeconds * 1000);
  const time = new Intl.DateTimeFormat("en-GB", {
    timeZone: timezone,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23"
  }).format(now);
  const dateParts = new Intl.DateTimeFormat("en-GB", {
    timeZone: timezone,
    weekday: "long",
    day: "2-digit",
    month: "long",
    year: "numeric"
  }).formatToParts(now);
  const pick = function (type) {
    const part = dateParts.find(function (item) { return item.type === type; });
    return part ? part.value : "";
  };
  return {
    time: time,
    date: pick("weekday") + ", " + pick("day") + " " + pick("month") + " " + pick("year")
  };
}

function wholeNumber(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || !Number.isInteger(value)) {
    return null;
  }
  return value;
}

function describeWeather(code, isDay) {
  if (code === 0) {
    return { status: "Clear", scene: isDay ? "clear-day" : "clear-night" };
  }
  if (code === 1 || code === 2) {
    return { status: "Partly cloudy", scene: isDay ? "partly-cloudy" : "cloudy-night" };
  }
  if (code === 3) {
    return { status: "Overcast", scene: "cloudy" };
  }
  if (code === 45 || code === 48) {
    return { status: "Fog", scene: "fog" };
  }
  if ([51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82].indexOf(code) !== -1) {
    return { status: "Rain", scene: "rain" };
  }
  if ([71, 73, 75, 77, 85, 86].indexOf(code) !== -1) {
    return { status: "Snow", scene: "snow" };
  }
  if (code === 95 || code === 96 || code === 99) {
    return { status: "Thunderstorm", scene: "storm" };
  }
  return { status: "Cloudy", scene: "cloudy" };
}

function loadBrowserWeather(state) {
  const place = state.place;
  if (!place || typeof place.latitude !== "number" || typeof place.longitude !== "number") {
    return;
  }
  const requestId = ++weatherRequest;
  const url = "https://api.open-meteo.com/v1/forecast?latitude="
    + encodeURIComponent(place.latitude)
    + "&longitude=" + encodeURIComponent(place.longitude)
    + "&current=temperature_2m,weather_code,is_day&timezone=auto";
  fetch(url)
    .then(function (response) {
      if (!response.ok) {
        throw new Error("weather");
      }
      return response.json();
    })
    .then(function (payload) {
      if (requestId !== weatherRequest || !shown || shown.mode !== "automate") {
        return;
      }
      const current = payload && payload.current ? payload.current : {};
      const code = wholeNumber(current.weather_code);
      const isDayValue = wholeNumber(current.is_day);
      if (code === null || isDayValue === null) {
        throw new Error("weather");
      }
      const described = describeWeather(code, isDayValue === 1);
      const temperature = typeof current.temperature_2m === "number" ? current.temperature_2m : null;
      sendTemperature(temperature);
      applyState({
        mode: "automate",
        unix: shown.unix,
        timezone: shown.timezone,
        place: place,
        temp: typeof shown.temp === "number" ? shown.temp : null,
        weather: {
          status: described.status,
          scene: described.scene,
          place: place.name || "Here"
        }
      });
    })
    .catch(function () {
      if (requestId !== weatherRequest || !shown || shown.mode !== "automate" || shown.weather) {
        return;
      }
      document.body.dataset.scene = "cloudy";
      detail.textContent = ["Weather unavailable", temperatureLabel(shown.temp)].filter(Boolean).join("  ·  ");
    });
}

function temperatureLabel(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "";
  }
  return Math.round(value) + "\u00b0C";
}

function applyState(state) {
  const next = Object.assign({}, state);
  if (!Object.prototype.hasOwnProperty.call(state, "temp") && shown && typeof shown.temp === "number") {
    next.temp = shown.temp;
  }
  if (!next.weather && shown && shown.weather && (next.mode || "idle") === "automate" && shown.mode === "automate") {
    next.weather = shown.weather;
  }
  shown = next;
  state = next;
  if (typeof state.unix === "number") {
    clockMark = {
      unix: state.unix,
      at: Date.now(),
      timezone: state.timezone || "Asia/Jerusalem"
    };
  }
  const mode = state.mode || "idle";
  document.body.dataset.mode = mode;

  if (mode === "mellon") {
    weatherRequest += 1;
    doors.hidden = false;
    panel.hidden = true;
    return;
  }

  doors.hidden = true;
  panel.hidden = false;

  if (mode !== "automate") {
    weatherRequest += 1;
    document.body.dataset.scene = "idle";
    kicker.textContent = "Waiting";
    headline.textContent = "Ready";
    const temperature = temperatureLabel(state.temp);
    detail.textContent = temperature
      ? "Waiting for Mellon or Automate.  ·  " + temperature
      : "Waiting for Mellon or Automate.";
    return;
  }

  const placeName = (state.weather && state.weather.place) || (state.place && state.place.name) || "Here";
  kicker.textContent = placeName;
  paintClock();
  if (!state.weather) {
    document.body.dataset.scene = "idle";
    detail.textContent = ["Loading weather.", temperatureLabel(state.temp)].filter(Boolean).join("  ·  ");
    loadBrowserWeather(state);
    return;
  }

  document.body.dataset.scene = state.weather.scene || "cloudy";
}

function paintClock() {
  if (!shown || shown.mode !== "automate" || !clockMark) {
    return;
  }
  const unix = clockMark.unix + (Date.now() - clockMark.at) / 1000;
  const parts = clockParts(unix, clockMark.timezone);
  headline.textContent = parts.time;
  if (!shown.weather) {
    return;
  }
  detail.textContent = [parts.date, shown.weather.status, temperatureLabel(shown.temp)].filter(Boolean).join("  ·  ");
}

async function loadOnce() {
  try {
    const response = await fetch("/state", { cache: "no-store" });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    if (!response.ok) {
      return;
    }
    applyState(await response.json());
  } catch (_error) {
    return;
  }
}

function setClickPressed(pressed) {
  if (!clickButton) {
    return;
  }
  clickButton.setAttribute("aria-pressed", pressed ? "true" : "false");
}

function sendTemperature(temperature) {
  if (typeof temperature !== "number" || !Number.isFinite(temperature)) {
    return;
  }
  fetch("/temp", {
    method: "POST",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ temp: temperature })
  }).then(function (response) {
    if (response.status === 401) {
      window.location.assign("/login");
    }
  }).catch(function () {
    return;
  });
}

async function sendClick() {
  if (!clickButton || clickButton.disabled) {
    return;
  }
  clickButton.disabled = true;
  setClickPressed(true);
  try {
    const response = await fetch("/click", { method: "POST", cache: "no-store" });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    if (!response.ok) {
      setClickPressed(false);
    }
  } catch (_error) {
    setClickPressed(false);
  } finally {
    clickButton.disabled = false;
    window.setTimeout(function () {
      setClickPressed(false);
    }, 700);
  }
}

function listen() {
  const source = new EventSource("/updates");
  source.onmessage = function (event) {
    try {
      applyState(JSON.parse(event.data));
    } catch (_error) {
      return;
    }
  };
  source.onerror = function () {
    source.close();
  };
}

function initialState() {
  const node = document.getElementById("initial-state");
  if (!node || !node.textContent) {
    return null;
  }
  try {
    const parsed = JSON.parse(node.textContent);
    if (!parsed || typeof parsed !== "object") {
      return null;
    }
    return parsed;
  } catch (_error) {
    return null;
  }
}

const starting = initialState();
if (starting) {
  applyState(starting);
} else {
  loadOnce();
}
if (clickButton) {
  clickButton.addEventListener("click", function () {
    sendClick();
  });
}
listen();
window.setInterval(paintClock, 1000);
