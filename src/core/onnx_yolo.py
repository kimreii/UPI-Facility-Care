import ast
import os
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import onnxruntime as ort


class _ArrayWrapper:
    """Wrapper ringan agar kompatibel dengan pola `.cpu().numpy()` milik Ultralytics."""

    def __init__(self, arr: np.ndarray):
        self._arr = arr

    def cpu(self) -> "_ArrayWrapper":
        return self

    def numpy(self) -> np.ndarray:
        return self._arr

    def __getitem__(self, idx: int) -> Any:
        val = self._arr[idx]
        if isinstance(val, np.ndarray):
            return _ArrayWrapper(val)
        return val


class _OnnxBox:
    def __init__(self, xyxy: np.ndarray, conf: float, cls_id: int):
        self.xyxy = _ArrayWrapper(np.array([xyxy], dtype=np.float32))
        self.conf = np.array([conf], dtype=np.float32)
        self.cls = np.array([cls_id], dtype=np.float32)


class _OnnxResult:
    def __init__(self, boxes: List[_OnnxBox]):
        self.boxes = boxes


class OnnxYOLO:
    """
    Runner YOLOv8 ultra-ringan berbasis ONNX Runtime (CPU) tanpa PyTorch/Ultralytics.
    Hemat RAM (~150-200 MB total) sehingga lancar di Render Free Tier (512 MB RAM).
    """

    def __init__(self, onnx_path: str, fallback_names: Optional[Dict[int, str]] = None):
        if not os.path.exists(onnx_path):
            raise FileNotFoundError(f"Model ONNX tidak ditemukan: {onnx_path}")

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = 2
        sess_opts.inter_op_num_threads = 1
        sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.session = ort.InferenceSession(
            onnx_path,
            sess_options=sess_opts,
            providers=["CPUExecutionProvider"],
        )
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        shape = inp.shape
        self.img_h = int(shape[2]) if isinstance(shape[2], int) else 512
        self.img_w = int(shape[3]) if isinstance(shape[3], int) else 512

        meta = self.session.get_modelmeta().custom_metadata_map or {}
        self.names: Dict[int, str] = {}
        if "names" in meta:
            try:
                parsed = ast.literal_eval(meta["names"])
                if isinstance(parsed, dict):
                    self.names = {int(k): str(v) for k, v in parsed.items()}
                elif isinstance(parsed, list):
                    self.names = {i: str(v) for i, v in enumerate(parsed)}
            except Exception:
                pass
        if not self.names and fallback_names:
            self.names = dict(fallback_names)

    def _letterbox(self, img: np.ndarray):
        orig_h, orig_w = img.shape[:2]
        r = min(self.img_w / float(orig_w), self.img_h / float(orig_h))
        new_w = int(round(orig_w * r))
        new_h = int(round(orig_h * r))
        dw = (self.img_w - new_w) / 2.0
        dh = (self.img_h - new_h) / 2.0

        resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        top = int(round(dh - 0.1))
        bottom = int(round(dh + 0.1))
        left = int(round(dw - 0.1))
        right = int(round(dw + 0.1))
        padded = cv2.copyMakeBorder(
            resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114)
        )
        return padded, r, dw, dh

    def predict(
        self,
        source: np.ndarray,
        conf: float = 0.25,
        imgsz: int = 512,
        iou: float = 0.45,
        verbose: bool = False,
    ) -> List[_OnnxResult]:
        orig_h, orig_w = source.shape[:2]
        padded, r, dw, dh = self._letterbox(source)

        rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
        blob = rgb.astype(np.float32) / 255.0
        blob = np.transpose(blob, (2, 0, 1))[None, ...]

        outputs = self.session.run(None, {self.input_name: blob})[0]
        # YOLOv8 output: (1, 4 + num_classes, num_anchors) -> (num_anchors, 4 + num_classes)
        preds = np.squeeze(outputs, axis=0)
        if preds.shape[0] < preds.shape[1]:
            preds = preds.T

        boxes_xywh = preds[:, :4]
        class_scores = preds[:, 4:]
        cls_ids = np.argmax(class_scores, axis=1)
        scores = class_scores[np.arange(len(cls_ids)), cls_ids]

        keep = scores >= conf
        if not np.any(keep):
            return [_OnnxResult([])]

        boxes_xywh = boxes_xywh[keep]
        scores = scores[keep]
        cls_ids = cls_ids[keep]

        # cx, cy, w, h -> x1, y1, w, h (untuk cv2.dnn.NMSBoxes)
        cx = boxes_xywh[:, 0]
        cy = boxes_xywh[:, 1]
        bw = boxes_xywh[:, 2]
        bh = boxes_xywh[:, 3]
        x1 = cx - bw / 2.0
        y1 = cy - bh / 2.0

        nms_boxes = np.stack([x1, y1, bw, bh], axis=1).tolist()
        indices = cv2.dnn.NMSBoxes(nms_boxes, scores.tolist(), conf, iou)

        result_boxes: List[_OnnxBox] = []
        if len(indices) > 0:
            for idx in np.array(indices).flatten():
                bx1 = max(0.0, min(float(orig_w), (x1[idx] - dw) / r))
                by1 = max(0.0, min(float(orig_h), (y1[idx] - dh) / r))
                bx2 = max(0.0, min(float(orig_w), (x1[idx] + bw[idx] - dw) / r))
                by2 = max(0.0, min(float(orig_h), (y1[idx] + bh[idx] - dh) / r))
                result_boxes.append(
                    _OnnxBox(
                        xyxy=np.array([bx1, by1, bx2, by2], dtype=np.float32),
                        conf=float(scores[idx]),
                        cls_id=int(cls_ids[idx]),
                    )
                )

        return [_OnnxResult(result_boxes)]
