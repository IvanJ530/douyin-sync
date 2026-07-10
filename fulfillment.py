#!/usr/bin/env python3
"""
抖藏同步 — Fulfillment Automation
=================================
每天检查新订单 → 触发抖音抓取 → 写入 Obsidian 金库 → 通知客户

运行方式：
  python fulfillment.py --check-orders    # 检查新订单
  python fulfillment.py --process <id>    # 处理指定订单
  python fulfillment.py --daily           # 每日定时任务

客户数据流：
  爱发电 Webhook → orders.json → fulfillment.py → MediaCrawler → Obsidian
"""

import json
import os
import sys
import subprocess
import hashlib
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

# === 配置 ===
ORDERS_FILE = Path(__file__).parent / "data" / "orders.json"
CUSTOMERS_FILE = Path(__file__).parent / "data" / "customers.json"
MEDIACRAWLER_DIR = Path("D:/Desktop/Hermes/Extra-Services/MediaCrawler")
DOUYIN_SCRIPT = MEDIACRAWLER_DIR / "douyin_daily.py"
OBSIDIAN_VAULT = Path("D:/Desktop/AI-Memory")

# === 订单状态机 ===
STATUSES = {
    "pending":       "待处理 — 已付款，等待 Cookie",
    "cookie_ok":     "Cookie 已提供，等待首次同步",
    "syncing":       "同步中",
    "active":        "正常运行中",
    "cookie_expired":"Cookie 过期，等待客户更新",
    "cancelled":     "已取消",
    "paused":        "已暂停",
}

class OrderManager:
    def __init__(self):
        self.orders = self._load_json(ORDERS_FILE, [])
        self.customers = self._load_json(CUSTOMERS_FILE, {})

    def _load_json(self, path: Path, default):
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        return default

    def _save(self):
        ORDERS_FILE.write_text(json.dumps(self.orders, ensure_ascii=False, indent=2), encoding="utf-8")
        CUSTOMERS_FILE.write_text(json.dumps(self.customers, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_order(self, customer_id: str, plan: str, source: str = "afdian"):
        """添加新订单（由 Webhook 触发）"""
        order = {
            "id": f"order-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{hashlib.md5(customer_id.encode()).hexdigest()[:6]}",
            "customer_id": customer_id,
            "plan": plan,  # basic / standard / pro
            "status": "pending",
            "source": source,
            "created_at": datetime.now().isoformat(),
            "cookie_provided_at": None,
            "cookie_expires_at": None,
            "last_sync_at": None,
            "sync_count": 0,
            "notes": [],
        }
        self.orders.append(order)
        if customer_id not in self.customers:
            self.customers[customer_id] = {
                "id": customer_id,
                "source": source,
                "first_order": datetime.now().isoformat(),
                "total_orders": 0,
                "cookie_hash": None,
            }
        self.customers[customer_id]["total_orders"] += 1
        self._save()
        return order

    def get_pending(self):
        return [o for o in self.orders if o["status"] == "pending"]

    def get_active(self):
        return [o for o in self.orders if o["status"] in ("active", "syncing")]

    def get_expired(self):
        return [o for o in self.orders if o["status"] == "cookie_expired"]

    def update_status(self, order_id: str, status: str, note: str = ""):
        for o in self.orders:
            if o["id"] == order_id:
                o["status"] = status
                if note:
                    o["notes"].append(f"[{datetime.now().isoformat()}] {note}")
                self._save()
                return o
        return None

    def run_sync(self, order_id: str, cookie_str: str):
        """执行一次同步"""
        order = next((o for o in self.orders if o["id"] == order_id), None)
        if not order:
            return {"error": "Order not found"}

        order["status"] = "syncing"
        self._save()

        # 写入临时 Cookie 文件
        cookie_path = MEDIACRAWLER_DIR / f"customer_cookies_{order['customer_id']}.json"
        cookie_path.write_text(cookie_str, encoding="utf-8")

        try:
            # 调用 MediaCrawler 管道
            env = os.environ.copy()
            env["DOUYIN_COOKIE_FILE"] = str(cookie_path)
            env["OBSIDIAN_VAULT_PATH"] = str(OBSIDIAN_VAULT)
            env["CUSTOMER_ID"] = order["customer_id"]

            result = subprocess.run(
                [sys.executable, str(DOUYIN_SCRIPT)],
                cwd=str(MEDIACRAWLER_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=600,  # 10 分钟超时
            )

            if result.returncode == 0:
                order["status"] = "active"
                order["last_sync_at"] = datetime.now().isoformat()
                order["sync_count"] += 1
                order["notes"].append(f"[{datetime.now().isoformat()}] 同步成功: {result.stdout[:200]}")
                self._save()
                return {"status": "ok", "output": result.stdout[:500]}
            else:
                order["status"] = "cookie_expired" if "cookie" in result.stderr.lower() else "pending"
                order["notes"].append(f"[{datetime.now().isoformat()}] 同步失败: {result.stderr[:200]}")
                self._save()
                return {"status": "error", "output": result.stderr[:500]}

        except subprocess.TimeoutExpired:
            order["status"] = "pending"
            order["notes"].append(f"[{datetime.now().isoformat()}] 同步超时")
            self._save()
            return {"status": "timeout"}

    def daily_report(self):
        """每日报告：活跃客户数、同步状态、待处理订单"""
        active = self.get_active()
        pending = self.get_pending()
        expired = self.get_expired()

        return {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "active_customers": len(active),
            "pending_orders": len(pending),
            "expired_cookies": len(expired),
            "total_syncs_today": sum(o.get("sync_count", 0) for o in active),
            "revenue_mrr": len(active) * 29,  # 假设全部标准版
            "orders": [
                {"id": o["id"], "customer": o["customer_id"], "status": o["status"],
                 "plan": o["plan"], "last_sync": o.get("last_sync_at")}
                for o in (active + pending + expired)[:10]
            ]
        }


def main():
    import argparse
    parser = argparse.ArgumentParser(description="抖藏同步 Fulfillment")
    parser.add_argument("--check-orders", action="store_true")
    parser.add_argument("--process", type=str)
    parser.add_argument("--daily", action="store_true")
    parser.add_argument("--add-order", type=str)
    parser.add_argument("--plan", type=str, default="standard")
    args = parser.parse_args()

    mgr = OrderManager()

    if args.daily:
        report = mgr.daily_report()
        print(json.dumps(report, ensure_ascii=False, indent=2))

        # 处理到期 Cookie
        for order in mgr.get_expired():
            print(f"⚠️  Cookie 过期: {order['customer_id']} ({order['id']})")
            # TODO: 发送微信通知

    elif args.check_orders:
        pending = mgr.get_pending()
        print(f"待处理订单: {len(pending)}")
        for o in pending:
            print(f"  {o['id']} — {o['customer_id']} ({o['plan']})")

    elif args.add_order:
        order = mgr.add_order(args.add_order, args.plan)
        print(f"订单已创建: {order['id']}")

    elif args.process:
        # 需要 Cookie 文件路径
        cookie_file = Path(f"customer_cookies_{args.process}.json")
        if cookie_file.exists():
            cookie_str = cookie_file.read_text()
            result = mgr.run_sync(args.process, cookie_str)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"Cookie 文件不存在: {cookie_file}")


if __name__ == "__main__":
    main()
