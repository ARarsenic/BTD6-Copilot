"""Interactive multi-exit calibration on a normalized game client image."""

from copy import deepcopy
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4
import json
import os
import re
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import cv2
import numpy as np

from ..guardian.observer import Observer
from ..guardian.route import ROUTE_FIELDS, map_routes
from ..paths import DEFAULT_CONFIG, MAPS, resolve_config
from ..recording.offline import load_json
from ..common import load_image


def normalized(path):
    image = load_image(path)
    h, w = image.shape[:2]
    for label, height in (("16x9", 540), ("16x10", 600)):
        if abs((w/h) / (960/height) - 1) <= .005:
            return label, cv2.resize(image, (960, height), interpolation=cv2.INTER_AREA)
    raise ValueError("请选择完整的 16:9 或 16:10 游戏客户区截图。")


def initial_config(label, size):
    base = load_json(DEFAULT_CONFIG.with_name(label + ".json"))
    base = {**base, **map_routes(base)[0]}
    config = {key: base[key] for key in ("landmarks", "visibility", "corridor_radius_px",
              "warn_eta_s", "urgent_eta_s", "urgent_distance_px", "near_exit")}
    config.update(reference_size=size, path=[], guide_arrows=[], settings_anchor=0,
                  anchors=[base["anchors"][base["settings_anchor"]]])
    config["landmarks"]["scene_anchors"] = [0]
    return config


def project_routes(source, size):
    config = load_json(resolve_config(source))
    w, h = config["reference_size"]
    routes = deepcopy(map_routes(config))
    for route in routes:
        for key in ("path", "bad_approach_path"):
            if key not in route:
                continue
            route[key] = [
                [int(np.clip(round(x*size[0]/w), 0, size[0]-1)),
                 int(np.clip(round((y-h/2)*size[0]/w+size[1]/2), 0, size[1]-1))]
                for x, y in route[key]
            ]
    return routes


def publish_reference(staged, destination):
    """Keep existing references valid until the new JSON is committed."""
    version = 1
    while True:
        candidate = destination if version == 1 else destination.with_stem(f"{destination.stem}_v{version}")
        try:
            if os.name == "nt":
                staged.rename(candidate)  # Windows refuses to replace an existing name.
            else:
                os.link(staged, candidate)
            return candidate.name
        except FileExistsError:
            if candidate.read_bytes() == staged.read_bytes():
                return candidate.name
            version += 1


def save_profile(path, config, clean, guide):
    from ..vision.visibility import Landmarks

    cfg = deepcopy(config)
    for index, route in enumerate(map_routes(cfg), 1):
        points = np.asarray(route["path"])
        if len(points) < 2 or np.linalg.norm(np.diff(points, axis=0), axis=1).sum() <= 8:
            raise ValueError(f"出口 {index} 路线太短，请沿前进方向标出至少两个点。")
    if len(cfg["anchors"]) < 3:
        raise ValueError("请至少框选两个地图地标，紫色齿轮框单独计算。")
    landmarks = Landmarks(clean, cfg["anchors"], cfg["landmarks"])
    if landmarks.match(clean).offset != (0, 0):
        raise ValueError("地标无法对齐。请框选有纹理、相距至少 155 像素的固定地标。")
    path.parent.mkdir(parents=True, exist_ok=True)
    # On Windows a same-volume rename preserves the file ACL. Stage directly
    # in the map folder so the published files inherit its normal permissions.
    with ExitStack() as cleanup:
        prefix = uuid4().hex
        assets = {}
        for key, role, image in (("reference", "clean", clean), ("guide_reference", "guide", guide)):
            ok, png = cv2.imencode(".png", image)
            if not ok:
                raise ValueError("参考图编码失败。")
            cfg[key] = f"{path.parent.name}_{path.stem}_{role}.png"
            staged = path.parent / f".{prefix}-{role}.png"
            with staged.open("xb") as stream:
                cleanup.callback(staged.unlink, missing_ok=True)
                stream.write(png)
            assets[key] = staged
        observer = Observer(cfg, assets["reference"], assets["guide_reference"])
        if observer.between_rounds(clean):
            raise ValueError("箭头框也匹配了干净底图。请缩小箭头框或调整搜索范围。")
        if cfg["guide_arrows"] and not observer.between_rounds(guide):
            raise ValueError("箭头参考帧未通过识别，请检查箭头框及搜索区。")
        for key, staged in assets.items():
            cfg[key] = publish_reference(staged, path.parent / cfg[key])
        output = path.parent / f".{prefix}-{path.name}"
        with output.open("x", encoding="utf-8") as stream:
            cleanup.callback(output.unlink, missing_ok=True)
            stream.write(json.dumps(cfg, indent=2, ensure_ascii=False)+"\n")
        output.replace(path)


MODES = {"path": "出口路线", "anchors": "地图地标", "gear": "设置齿轮",
         "arrow": "引导箭头", "search": "箭头搜索区"}
HINTS = {"path": "顺着气球方向点击加点，最后一点为出口。拖动已有点可修正位置。",
         "anchors": "拖框选择固定且有纹理的地标，至少两个，尽量分散。",
         "gear": "已按比例预填。若框偏移，紧贴设置齿轮重新拖框。",
         "arrow": "在回合间截图上紧贴一个箭头拖框。可标多个箭头。",
         "search": "拖框覆盖最近一个箭头的移动范围，需包含整个箭头框。"}


class Editor:
    def __init__(self, root, path, cfg, clean, guide, has_guide):
        self.root, self.path, self.cfg = root, path, cfg
        self.clean, self.guide, self.has_guide = clean, guide, has_guide
        cfg["routes"] = map_routes(cfg)
        for key in ROUTE_FIELDS:
            cfg.pop(key, None)
        self.active = 0
        self.history = []
        self.start = self.drag = self.point_index = None
        self.mode = tk.StringVar(value="path")
        self.hint = tk.StringVar()
        root.title(f"地图标定 · {path.parent.name} · {path.stem}")
        bar = ttk.Frame(root, padding=6)
        bar.pack(fill="x")
        for key, label in MODES.items():
            btn = ttk.Radiobutton(bar, text=label, variable=self.mode, value=key, command=self.draw)
            btn.pack(side="left")
            if key in ("arrow", "search") and not has_guide:
                btn.state(["disabled"])
        ttk.Button(bar, text="撤销", command=self.undo).pack(side="left", padx=6)
        ttk.Button(bar, text="清空当前项", command=self.clear).pack(side="left")
        ttk.Button(bar, text="保存配置", command=self.save).pack(side="right")
        options = ttk.Frame(root, padding=(6,0))
        options.pack(fill="x")
        self.selector = ttk.Combobox(options, state="readonly", width=9)
        self.selector.pack(side="left")
        self.selector.bind("<<ComboboxSelected>>", lambda _: self.select_route(self.selector.current()))
        ttk.Button(options, text="添加路线", command=self.add_route).pack(side="left")
        self.remove_button = ttk.Button(options, text="删除路线", command=self.remove_route)
        self.remove_button.pack(side="left", padx=(0, 10))
        for key, title in (("corridor_radius_px", "监测半宽"), ("urgent_distance_px", "紧急段长度")):
            ttk.Label(options, text=title+"（像素）").pack(side="left")
            field = ttk.Spinbox(options, from_=1, to=960, width=5)
            field.set(self.route[key])
            field.pack(side="left", padx=(0,12))
            def apply(event=None, widget=field, name=key):
                try:
                    value = int(widget.get())
                    if not 1 <= value <= 960:
                        raise ValueError
                except ValueError:
                    widget.set(self.route[name])
                    return
                if value != self.route[name]:
                    self.remember()
                    self.route[name] = value
                    self.draw()
            field.configure(command=apply)
            field.bind("<Return>", apply)
            field.bind("<FocusOut>", apply)
            setattr(self, key, field)
        self.refresh_routes()
        self.canvas = tk.Canvas(root, width=960, height=clean.shape[0], highlightthickness=0, bg="#171717")
        self.canvas.pack(fill="both", expand=True)
        ttk.Label(root, textvariable=self.hint, padding=5).pack(anchor="w")
        self.canvas.bind("<Configure>", self.draw)
        self.canvas.bind("<Button-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.motion)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        root.bind("<Control-z>", lambda _: self.undo())
        root.protocol("WM_DELETE_WINDOW", self.close)

    @property
    def route(self):
        return self.cfg["routes"][self.active]

    def refresh_routes(self):
        names = [f"出口 {i+1}" for i in range(len(self.cfg["routes"]))]
        self.selector.configure(values=names)
        self.selector.current(self.active)
        self.remove_button.state(["disabled" if len(names) == 1 else "!disabled"])
        for key in ("corridor_radius_px", "urgent_distance_px"):
            getattr(self, key).set(self.route[key])

    def select_route(self, index):
        self.active = index
        self.point_index = self.start = self.drag = None
        self.mode.set("path")
        self.refresh_routes()
        self.draw()

    def add_route(self):
        self.remember()
        self.cfg["routes"].append({"path": [], "corridor_radius_px": self.route["corridor_radius_px"],
                                   "urgent_distance_px": self.route["urgent_distance_px"]})
        self.select_route(len(self.cfg["routes"]) - 1)

    def remove_route(self):
        if len(self.cfg["routes"]) > 1:
            self.remember()
            self.cfg["routes"].pop(self.active)
            self.select_route(min(self.active, len(self.cfg["routes"]) - 1))

    def remember(self):
        self.history.append((deepcopy(self.cfg), self.active))
        self.history = self.history[-80:]

    def undo(self):
        if self.history:
            self.cfg, self.active = self.history.pop()
            self.refresh_routes()
            self.draw()

    def close(self):
        if not self.history or messagebox.askyesno("退出标定", "放弃本次尚未保存的修改？", parent=self.root):
            self.root.destroy()

    def clear(self):
        mode = self.mode.get()
        if mode == "gear":
            return
        self.remember()
        if mode == "path":
            self.route["path"] = []
        elif mode == "anchors":
            gear = self.cfg["anchors"][self.cfg["settings_anchor"]]
            self.cfg.update(anchors=[gear], settings_anchor=0)
            self.cfg["landmarks"]["scene_anchors"] = [0]
        elif mode == "search" and self.cfg["guide_arrows"]:
            arrow = self.cfg["guide_arrows"][-1]
            arrow["search"] = arrow["patch"][:]
        else:
            self.cfg["guide_arrows"] = []
        self.draw()

    def position(self, event):
        ox, oy, w, h = self.bounds
        x = int(np.floor((event.x-ox)*960/w))
        y = int(np.floor((event.y-oy)*self.clean.shape[0]/h))
        if 0 <= x < 960 and 0 <= y < self.clean.shape[0]:
            return [x,y]
        return None

    def press(self, event):
        self.start = self.position(event)
        self.point_index = None
        if self.start and self.mode.get() == "path":
            for i,p in enumerate(self.route["path"]):
                if np.linalg.norm(np.subtract(p,self.start)) <= 6:
                    self.point_index = i
                    break

    def motion(self, event):
        if self.start:
            self.drag = self.position(event)
            self.draw()

    def release(self, event):
        end, start = self.position(event), self.start
        self.start = self.drag = None
        if start and end:
            mode = self.mode.get()
            if mode == "path":
                self.remember()
                if self.point_index is None:
                    self.route["path"].append(end)
                else:
                    self.route["path"][self.point_index] = end
            else:
                x,y = map(min, zip(start,end))
                w,h = abs(start[0]-end[0])+1, abs(start[1]-end[1])+1
                if min(w,h) >= 5:
                    self.set_box(mode, [x,y,w,h])
        self.draw()

    def set_box(self, mode, box):
        arrows = self.cfg["guide_arrows"]
        x,y,w,h = box
        if mode == "search":
            if not arrows:
                return
            a,b,c,d = arrows[-1]["patch"]
            if not (x <= a and y <= b and a+c <= x+w and b+d <= y+h):
                messagebox.showinfo("搜索区", "搜索区需要包含最近一个箭头框。", parent=self.root)
                return
        self.remember()
        if mode == "anchors":
            self.cfg["anchors"].append(box)
        elif mode == "gear":
            self.cfg["anchors"][self.cfg["settings_anchor"]] = box
        elif mode == "arrow":
            arrows.append({"patch": box, "search": box[:]})
        else:
            arrows[-1]["search"] = box

    def draw(self, event=None):
        mode = self.mode.get()
        image = (self.guide if mode in ("arrow","search") else self.clean).copy()
        for i, other in enumerate(self.cfg["routes"]):
            if i != self.active and other["path"]:
                pts = np.asarray(other["path"], np.int32)
                cv2.polylines(image, [pts], False, (160, 160, 160), 2)
                cv2.putText(image, f"E{i+1}", tuple(pts[-1]), 0, .6, (255,255,255), 2)
        route = np.array(self.route["path"], dtype=np.int32)
        if self.drag and self.point_index is not None and mode == "path":
            route[self.point_index] = self.drag
        if len(route) >= 2:
            overlay = image.copy()
            cv2.polylines(overlay,[route],False,(200,200,0),2*self.route["corridor_radius_px"])
            image = cv2.addWeighted(overlay,.30,image,.70,0)
            cv2.polylines(image,[route],False,(255,245,35),2)
            remaining = self.route["urgent_distance_px"]
            for a,b in reversed(list(zip(route,route[1:]))):
                length = np.linalg.norm(b-a)
                if length and remaining > 0:
                    u = np.rint(b+(a-b)*min(1,remaining/length)).astype(int)
                    cv2.line(image,u,b,(0,130,255),3)
                remaining -= length
        for i,p in enumerate(route):
            cv2.circle(image,p,4,(40,220,255),-1)
            cv2.putText(image,str(i+1),p+[4,-4],0,.45,(40,220,255),1)
        def rect(box, color):
            x,y,w,h = box
            cv2.rectangle(image,(x,y),(x+w-1,y+h-1),color,2)
        for i,box in enumerate(self.cfg["anchors"]):
            rect(box,(220,85,255) if i == self.cfg["settings_anchor"] else (80,230,100))
        if mode in ("arrow","search"):
            for arrow in self.cfg["guide_arrows"]:
                rect(arrow["search"],(255,160,70))
                rect(arrow["patch"],(0,235,255))
        if self.start and self.drag and mode != "path":
            cv2.rectangle(image,self.start,self.drag,(255,255,255),1)
        cw,ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        scale = min(cw/960,ch/image.shape[0])
        w,h = max(1,round(960*scale)),max(1,round(image.shape[0]*scale))
        self.bounds = ((cw-w)//2,(ch-h)//2,w,h)
        shown = cv2.resize(image,(w,h),interpolation=cv2.INTER_AREA)
        self.photo = tk.PhotoImage(data=cv2.imencode(".ppm",shown)[1].tobytes(),format="PPM")
        self.canvas.delete("all")
        self.canvas.create_image(*self.bounds[:2],anchor="nw",image=self.photo)
        self.hint.set(HINTS[mode]+"   青色带为监测范围，橙线为出口紧急段。")

    def save(self):
        self.canvas.focus_set()
        self.root.update_idletasks()
        if self.path.exists() and not messagebox.askyesno("更新配置", f"保存修改到 {self.path.name}？", parent=self.root):
            return
        try:
            save_profile(self.path,self.cfg,self.clean,self.guide)
        except (ValueError, OSError, cv2.error) as exc:
            messagebox.showerror("无法保存标定", str(exc), parent=self.root)
            return
        self.history.clear()
        print(f"Saved map profile: {self.path}",flush=True)
        messagebox.showinfo("标定已保存", str(self.path), parent=self.root)


def edit_map(args):
    slug = args.map.strip().lower().replace(" ", "_")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*",slug) or Path(slug).is_reserved():
        raise ValueError("请使用英文字母、数字、下划线或短横线命名地图目录。")
    root = tk.Tk()
    root.withdraw()
    try:
        reference = args.reference or filedialog.askopenfilename(parent=root,title="选择干净的游戏客户区截图")
        if not reference:
            return 0
        label, clean = normalized(Path(reference))
        path = MAPS / slug / (label+".json")
        size = [960,clean.shape[0]]
        cfg = load_json(path) if path.exists() else initial_config(label,size)
        guide_path = args.guide
        if not guide_path and cfg.get("guide_arrows"):
            guide_path = path.parent / cfg["guide_reference"]
        if not guide_path:
            guide_path = filedialog.askopenfilename(parent=root,title="选择回合间箭头截图（取消可跳过）")
        guide = clean
        if guide_path:
            other, guide = normalized(Path(guide_path))
            if other != label:
                raise ValueError("底图和箭头图需要相同宽高比。")
        source = args.route_from
        if not source and not path.exists():
            sibling = path.with_name("16x10.json" if label == "16x9" else "16x9.json")
            if sibling.exists():
                source = sibling
        if source:
            cfg["routes"] = project_routes(source, size)
        Editor(root,path,cfg,clean,guide,bool(guide_path))
        root.deiconify()
        root.mainloop()
    finally:
        if root.tk.call("info","commands","."):
            root.destroy()
    return 0
