function loadMapSdk(key) {
  if (window.kakao?.maps?.Map) return Promise.resolve(window.kakao.maps);
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    const url = new URL("https://dapi.kakao.com/v2/maps/sdk.js");
    url.searchParams.set("appkey", key);
    url.searchParams.set("autoload", "false");
    script.src = url.href;
    script.async = true;
    const timeout = setTimeout(() => {
      script.remove();
      reject(new Error("지도 응답이 지연됐어요. 잠시 후 다시 열어 주세요."));
    }, 8000);
    function fail() {
      clearTimeout(timeout);
      script.remove();
      reject(new Error("카카오 지도를 불러오지 못했어요. JavaScript 키와 등록 주소를 확인해 주세요."));
    }
    script.addEventListener("error", fail);
    script.addEventListener("load", () => {
      const maps = window.kakao?.maps;
      if (!maps?.load) {
        fail();
        return;
      }
      maps.load(() => {
        clearTimeout(timeout);
        resolve(maps);
      });
    });
    document.head.append(script);
  });
}

export async function openCourseMap(element, key, onPick) {
  const maps = await loadMapSdk(key);
  const map = new maps.Map(element, { center: new maps.LatLng(35.8714, 128.6014), level: 6 });
  const markers = {};
  const lines = [];
  const labels = { start: "출발", turnaround: "반환", waypoint: "경유" };
  maps.event.addListener(map, "click", ({ latLng }) => {
    onPick({ latitude: latLng.getLat(), longitude: latLng.getLng() });
  });

  function setPoints(points, fit = false) {
    const bounds = new maps.LatLngBounds();
    for (const [role, label] of Object.entries(labels)) {
      const point = points[role];
      if (!point) {
        markers[role]?.setMap(null);
        continue;
      }
      const position = new maps.LatLng(point.latitude, point.longitude);
      if (!markers[role]) {
        const content = document.createElement("span");
        content.className = `map-pin ${role}`;
        content.textContent = label;
        markers[role] = new maps.CustomOverlay({ position, content, yAnchor: .5, zIndex: 3 });
      }
      markers[role].setPosition(position);
      markers[role].setMap(map);
      bounds.extend(position);
    }
    if (fit && !bounds.isEmpty()) {
      if (points.start && points.turnaround) map.setBounds(bounds, 30);
      else map.setCenter(bounds.getSouthWest());
    }
  }

  function setRoute(course, fit = false) {
    while (lines.length) lines.pop().setMap(null);
    if (!course) return;
    const bounds = new maps.LatLngBounds();
    const legs = [
      { points: course.outward.path_points, color: "#28573d", weight: 7, style: "solid" },
      { points: course.returning.path_points, color: "#245caa", weight: 4, style: "shortdash" },
    ];
    for (const leg of legs) {
      if (leg.points.length < 2) continue;
      const path = leg.points.map(([longitude, latitude]) => new maps.LatLng(latitude, longitude));
      lines.push(new maps.Polyline({
        map, path, strokeColor: leg.color, strokeWeight: leg.weight, strokeStyle: leg.style, strokeOpacity: .95,
      }));
      for (const point of path) bounds.extend(point);
    }
    for (const point of [course.start, course.turnaround, course.waypoint]) {
      if (point) bounds.extend(new maps.LatLng(point.latitude, point.longitude));
    }
    if (fit && lines.length) map.setBounds(bounds, 34);
  }

  function focus(point) {
    map.setLevel(3);
    map.setCenter(new maps.LatLng(point.latitude, point.longitude));
  }

  return { setPoints, setRoute, focus };
}
