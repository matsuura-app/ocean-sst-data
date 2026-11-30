import csv
import json
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import numpy as np
from PIL import Image

# Swift側と同じ画像サイズ・範囲
WIDTH = 384
HEIGHT = 264

MIN_LAT = 24.0
MAX_LAT = 46.0
MIN_LON = 122.0
MAX_LON = 150.0

NEIGHBOR_COUNT = 8
MAX_DISTANCE = 2.25

JST = ZoneInfo("Asia/Tokyo")

CSV_FILE = Path("data/japan_sst.csv")
OUTPUT_DIR = Path("data/images")

# Swift側と同じカラー設定
COLOR_STOPS = [
    (5, 10, 20, 180),
    (10, 0, 100, 255),
    (15, 0, 220, 220),
    (20, 0, 190, 70),
    (24, 255, 230, 0),
    (27, 255, 130, 0),
    (30, 240, 0, 0),
    (33, 150, 0, 100),
]


def mercator_y(latitude):
    radians = np.radians(latitude)
    return np.log(np.tan(np.pi / 4.0 + radians / 2.0))


def inverse_mercator_y(value):
    return np.degrees(2.0 * np.arctan(np.exp(value)) - np.pi / 2.0)


def load_daily_points():
    daily = {}

    with CSV_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        required = {
            "data_time", "latitude", "longitude", "temperature"
        }
        if not required.issubset(reader.fieldnames or []):
            raise RuntimeError("CSVの列名が一致しません")

        for row in reader:
            try:
                data_time = datetime.strptime(
                    row["data_time"], "%Y-%m-%dT%H:%M"
                ).replace(tzinfo=timezone.utc)

                lat = float(row["latitude"])
                lon = float(row["longitude"])
                temp = float(row["temperature"])

                if not (-90 <= lat <= 90):
                    continue
                if not (-180 <= lon <= 180):
                    continue
                if not (-5 <= temp <= 45):
                    continue

            except (ValueError, TypeError):
                continue

            japan_date = data_time.astimezone(JST).strftime("%Y-%m-%d")

            # Swift側と同じ小数点以下4桁の地点キー
            key = f"{lat:.4f}_{lon:.4f}"

            previous = daily.setdefault(japan_date, {}).get(key)

            # 同じ地点では、その日の最新時刻を採用
            if previous is not None and previous[0] >= data_time:
                continue

            daily[japan_date][key] = (data_time, lat, lon, temp)

    return daily


def make_color_image(points):
    latitudes = np.array([p[1] for p in points], dtype=np.float64)
    longitudes = np.array([p[2] for p in points], dtype=np.float64)
    temperatures = np.array([p[3] for p in points], dtype=np.float64)

    image = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)

    top_y = mercator_y(MAX_LAT)
    bottom_y = mercator_y(MIN_LAT)

    color_temps = np.array([c[0] for c in COLOR_STOPS])
    color_values = np.array(
        [c[1:4] for c in COLOR_STOPS],
        dtype=np.float64
    )

    # 1行ずつ処理してメモリ使用量を抑える
    for y in range(HEIGHT):
        map_y = top_y + (bottom_y - top_y) * y / (HEIGHT - 1)
        latitude = float(inverse_mercator_y(map_y))
        cos_lat = math.cos(math.radians(latitude))

        x_values = np.linspace(MIN_LON, MAX_LON, WIDTH)

        d_lat = latitudes[None, :] - latitude
        d_lon = (longitudes[None, :] - x_values[:, None]) * cos_lat

        distances = d_lat * d_lat + d_lon * d_lon

        # 近い8地点を取得
        nearest_indices = np.argpartition(
            distances,
            NEIGHBOR_COUNT - 1,
            axis=1
        )[:, :NEIGHBOR_COUNT]

        nearest_distances = np.take_along_axis(
            distances, nearest_indices, axis=1
        )

        order = np.argsort(nearest_distances, axis=1)

        nearest_indices = np.take_along_axis(
            nearest_indices, order, axis=1
        )
        nearest_distances = np.take_along_axis(
            nearest_distances, order, axis=1
        )

        nearest_temps = temperatures[nearest_indices]

        valid = nearest_distances[:, 0] < MAX_DISTANCE

        if not np.any(valid):
            continue

        # Swift側と同じ逆距離加重
        exact = nearest_distances[:, 0] < 0.000001

        weighted = np.sum(
            nearest_temps / np.sqrt(
                np.maximum(nearest_distances, 1e-30)
            ),
            axis=1
        ) / np.sum(
            1.0 / np.sqrt(
                np.maximum(nearest_distances, 1e-30)
            ),
            axis=1
        )

        weighted[exact] = nearest_temps[exact, 0]

        values = np.clip(weighted, 5.0, 33.0)

        # Swift側と同じカラー停止点間の線形補間
        rgba = np.column_stack([
            np.interp(values, color_temps, color_values[:, channel])
            for channel in range(3)
        ]).astype(np.uint8)

        image[y, valid, :3] = rgba[valid, :3]
        image[y, valid, 3] = 255

    return Image.fromarray(image, mode="RGBA")


def main():
    if not CSV_FILE.exists():
        raise FileNotFoundError(CSV_FILE)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    daily = load_daily_points()

    if not daily:
        raise RuntimeError("有効な海水温データがありません")

    dates = sorted(daily.keys())[-5:]

    print(f"対象日数: {len(dates)}")

    expected_files = {
        f"sst_{date}.png" for date in dates
    }

    for date in dates:
        points = list(daily[date].values())

        print(f"生成中: {date} / 地点数: {len(points)}")

        image = make_color_image(points)

        output_file = OUTPUT_DIR / f"sst_{date}.png"
        image.save(output_file, format="PNG", optimize=True)

        print(f"保存完了: {output_file}")

    # 生成したPNGの日付一覧をJSONで保存
    manifest_file = Path("data/sst_dates.json")
    manifest_file.parent.mkdir(parents=True, exist_ok=True)

    manifest = {
        "dates": dates
    }

    manifest_file.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8"
    )
    print(f"日付一覧を保存: {manifest_file}")

    # 全画像の生成成功後に、古いSST画像だけを削除
    for old_file in OUTPUT_DIR.glob("sst_*.png"):
        if old_file.name not in expected_files:
            old_file.unlink()
            print(f"古い画像を削除: {old_file}")

    print("全画像の生成と整理が完了しました")


if __name__ == "__main__":
    main()
