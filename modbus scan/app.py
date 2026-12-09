from __future__ import annotations

import csv
import pathlib
import queue
import sys
import threading
import time
from tkinter import filedialog, messagebox
from tkinter.scrolledtext import ScrolledText

import ttkbootstrap as tb
from ttkbootstrap.constants import BOTH, LEFT, RIGHT, X, W

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.modbus_tools import DEFAULT_BAUDRATES, DEFAULT_FUNCTIONS, DEFAULT_PARITIES, DEFAULT_STOPBITS, LogBus, ScanConfig, ScanHit, list_serial_ports, parse_number_list, scan_modbus, serial_ports, validate_config


class ScannerApp(tb.Window):
    def __init__(self) -> None:
        super().__init__(title="Modbus Scanner", themename="darkly", size=(1120, 820))
        self.minsize(970, 680)

        self.log_bus = LogBus()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None

        self.port_var = tb.StringVar()
        self.address_start_var = tb.StringVar(value="1")
        self.address_end_var = tb.StringVar(value="247")
        self.registers_var = tb.StringVar(value="0,0x33")
        self.timeout_var = tb.StringVar(value="0.15")
        self.mode_var = tb.StringVar(value="discovery")
        self.first_var = tb.BooleanVar(value=True)
        self.events = queue.Queue()
        self.results = {}
        self.closing = False

        self.baud_vars = {value: tb.BooleanVar(value=value in (9600, 19200)) for value in DEFAULT_BAUDRATES}
        self.parity_vars = {value: tb.BooleanVar(value=value == "N") for value in DEFAULT_PARITIES}
        self.stopbits_vars = {value: tb.BooleanVar(value=(value == 1)) for value in DEFAULT_STOPBITS}
        self.function_vars = {value: tb.BooleanVar(value=value in (3, 4)) for value in DEFAULT_FUNCTIONS}

        self._settings_widgets: list = []
        self._hit_count = 0

        self._build()
        self.refresh_ports()
        self.after(100, self._drain_logs)
        self.after(200, self._watch_worker)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build(self) -> None:
        pad = {"padx": 12, "pady": 8}

        header = tb.Frame(self)
        header.pack(fill=X, padx=16, pady=(14, 0))
        tb.Label(header, text="Modbus RTU Scanner", font=("Segoe UI", 16, "bold")).pack(side=LEFT)
        self.status_lbl = tb.Label(header, text="● Простой", bootstyle="secondary")
        self.status_lbl.pack(side=RIGHT)

        settings = tb.Labelframe(self, text="Настройки", bootstyle="info")
        settings.pack(fill=X, **pad)

        row1 = tb.Frame(settings)
        row1.pack(fill=X, padx=10, pady=(8, 4))
        tb.Label(row1, text="COM порт:").pack(side=LEFT)
        self.port_box = tb.Combobox(row1, textvariable=self.port_var, width=16, state="readonly")
        self.port_box.pack(side=LEFT, padx=8)
        self.refresh_btn = tb.Button(row1, text="Обновить", bootstyle="secondary-outline", command=self.refresh_ports)
        self.refresh_btn.pack(side=LEFT)

        tb.Label(row1, text="   Адреса:").pack(side=LEFT, padx=(20, 0))
        addr_start = tb.Entry(row1, textvariable=self.address_start_var, width=6)
        addr_start.pack(side=LEFT, padx=(8, 2))
        tb.Label(row1, text="—").pack(side=LEFT)
        addr_end = tb.Entry(row1, textvariable=self.address_end_var, width=6)
        addr_end.pack(side=LEFT, padx=(2, 0))

        tb.Label(row1, text="   Timeout, с:").pack(side=LEFT, padx=(20, 0))
        timeout_entry = tb.Entry(row1, textvariable=self.timeout_var, width=8)
        timeout_entry.pack(side=LEFT, padx=8)

        row2 = tb.Frame(settings)
        row2.pack(fill=X, padx=10, pady=(4, 10))
        tb.Label(row2, text="Регистры:").pack(side=LEFT)
        registers_entry = tb.Entry(row2, textvariable=self.registers_var, width=40)
        registers_entry.pack(side=LEFT, padx=8)
        tb.Label(row2, text="напр. 0-32 или 0,1,2,100,256", bootstyle="secondary").pack(side=LEFT)

        mode_row = tb.Frame(settings)
        mode_row.pack(fill=X, padx=10, pady=(0, 8))
        for label, value in (("Поиск платы", "discovery"), ("Чтение регистров", "deep")):
            widget = tb.Radiobutton(mode_row, text=label, value=value, variable=self.mode_var, command=self._mode_changed)
            widget.pack(side=LEFT, padx=(0, 12))
            self._settings_widgets.append(widget)
        self.first_btn = tb.Checkbutton(mode_row, text="Стоп после первого ответа", variable=self.first_var)
        self.first_btn.pack(side=LEFT)
        self._settings_widgets.append(self.first_btn)
        self.port_info = tb.Label(settings, text="", bootstyle="secondary", wraplength=950)
        self.port_info.pack(fill=X, padx=10, pady=(0, 6))
        self.port_box.bind("<<ComboboxSelected>>", self._port_changed)
        tb.Label(settings, text="Moxa UPort 1150: в драйвере Windows выберите RS-485 2W (для двухпроводной линии).", bootstyle="secondary").pack(anchor=W, padx=10, pady=(0, 8))

        options = tb.Labelframe(self, text="Перебор параметров", bootstyle="warning")
        options.pack(fill=X, **pad)

        def chip_row(parent, label, values, var_map):
            row = tb.Frame(parent)
            row.pack(fill=X, padx=10, pady=6)
            tb.Label(row, text=label, width=12, bootstyle="secondary").pack(side=LEFT)
            for value in values:
                widget = tb.Checkbutton(
                    row, text=str(value), variable=var_map[value],
                    bootstyle="info-toolbutton",
                )
                widget.pack(side=LEFT, padx=(0, 6))
                self._settings_widgets.append(widget)

        chip_row(options, "Скорости", DEFAULT_BAUDRATES, self.baud_vars)
        chip_row(options, "Parity", DEFAULT_PARITIES, self.parity_vars)
        chip_row(options, "Stop bits", DEFAULT_STOPBITS, self.stopbits_vars)
        chip_row(options, "Функции", DEFAULT_FUNCTIONS, self.function_vars)

        self._settings_widgets.extend([self.port_box, self.refresh_btn, addr_start, addr_end, timeout_entry, registers_entry])

        action_row = tb.Frame(self)
        action_row.pack(fill=X, padx=12, pady=(0, 4))
        self.toggle_btn = tb.Button(action_row, text="Старт", bootstyle="success", width=14, command=self._toggle)
        self.toggle_btn.pack(side=LEFT)
        self.progress = tb.Progressbar(action_row, bootstyle="info-striped", mode="determinate")
        self.progress.pack(side=LEFT, fill=X, expand=True, padx=12)
        self.progress_lbl = tb.Label(action_row, text="0 / 0")
        self.progress_lbl.pack(side=LEFT, padx=(0, 10))
        self.hits_lbl = tb.Label(action_row, text="Найдено: 0", bootstyle="secondary")
        self.hits_lbl.pack(side=RIGHT)

        results = tb.Labelframe(self, text="Найдено", bootstyle="success")
        results.pack(fill=BOTH, expand=True, padx=12, pady=8)
        columns = ("baud", "parity", "stopbits", "address", "function", "register", "value", "response")
        table = tb.Frame(results)
        table.pack(fill=BOTH, expand=True, padx=6, pady=6)
        self.tree = tb.Treeview(table, columns=columns, show="headings", height=10, bootstyle="success")
        headings = {
            "baud": "Baud",
            "parity": "Parity",
            "stopbits": "Stop",
            "address": "Addr",
            "function": "Func",
            "register": "Reg",
            "value": "Значение / ошибка",
            "response": "RX HEX",
        }
        widths = {"baud": 90, "parity": 60, "stopbits": 60, "address": 60, "function": 60, "register": 90, "value": 150, "response": 270}
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], anchor="w")
        scroll = tb.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scroll.pack(side=RIGHT, fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack( fill=BOTH, expand=True, side=LEFT)
        self.tree.tag_configure("exception", foreground="#f0ad4e")
        buttons = tb.Frame(results)
        buttons.pack(fill=X, padx=6, pady=(0, 6))
        self.use_btn = tb.Button(buttons, text="Читать регистры выбранной платы", command=self._use_hit)
        self.use_btn.pack(side=LEFT)
        tb.Button(buttons, text="Экспорт CSV", command=self._export).pack(side=RIGHT)
        self.tree.bind("<Double-1>", lambda event: self._use_hit())

        log_frame = tb.Labelframe(self, text="Журнал", bootstyle="secondary")
        log_frame.pack(fill=BOTH, expand=True, padx=12, pady=(0, 12))
        self.log_text = ScrolledText(log_frame, height=8, wrap="word", font=("Consolas", 10), background="#222222", foreground="#eeeeee", insertbackground="#eeeeee", relief="flat", borderwidth=0)
        self.log_text.pack(fill=BOTH, expand=True, padx=6, pady=6)

    def refresh_ports(self) -> None:
        self.ports = {port.device: port for port in serial_ports()}
        self.port_box["values"] = list(self.ports)
        if self.port_var.get() not in self.ports:
            self.port_var.set(next(iter(self.ports), ""))
        self._port_changed()

    def _port_changed(self, event=None) -> None:
        port = self.ports.get(self.port_var.get())
        self.port_info.configure(text=f"{port.device}: {port.description}" if port else "COM-порты не найдены. Проверьте драйвер Moxa.")

    def _mode_changed(self) -> None:
        discovery = self.mode_var.get() == "discovery"
        self.first_btn.configure(state="normal" if discovery else "disabled")
        self.registers_var.set("0,0x33" if discovery else "0-32")

    def _set_settings_state(self, enabled: bool) -> None:
        for widget in self._settings_widgets:
            widget.configure(state=("readonly" if widget is self.port_box else "normal") if enabled else "disabled")
        self.use_btn.configure(state="normal" if enabled else "disabled")
        if enabled and self.mode_var.get() != "discovery":
            self.first_btn.configure(state="disabled")

    def _use_hit(self) -> None:
        if self.worker is not None:
            return
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("Чтение регистров", "Выберите ответ платы в таблице.", parent=self)
            return
        hit = self.results[selected[0]]
        for mapping, selected_value in ((self.baud_vars, hit.baudrate), (self.parity_vars, hit.parity), (self.stopbits_vars, hit.stopbits)):
            for value, var in mapping.items():
                var.set(value == selected_value)
        for var in self.function_vars.values():
            var.set(True)
        self.address_start_var.set(str(hit.address))
        self.address_end_var.set(str(hit.address))
        self.mode_var.set("deep")
        self._mode_changed()

    def _export(self) -> None:
        if not self.results:
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as file:
                writer = csv.writer(file, delimiter=";")
                writer.writerow(("baud", "parity", "stopbits", "address", "function", "register", "value", "exception", "response"))
                for hit in self.results.values():
                    writer.writerow((hit.baudrate, hit.parity, hit.stopbits, hit.address, hit.function_code, hit.register, hit.value, hit.is_exception, hit.response_hex))
        except OSError as exc:
            messagebox.showerror("Экспорт", str(exc), parent=self)

    def _toggle(self) -> None:
        if self.worker is not None:
            if self.worker.is_alive():
                self.stop_scan()
        else:
            self.start_scan()

    def start_scan(self) -> None:
        try:
            config = self._build_config()
        except Exception as exc:
            messagebox.showerror("Ошибка", str(exc), parent=self)
            return

        for item in self.tree.get_children():
            self.tree.delete(item)
        self.log_text.delete("1.0", "end")
        self.results.clear()
        self.progress.configure(value=0, maximum=1)
        self.progress_lbl.configure(text="0 / 0")
        self._hit_count = 0
        self.hits_lbl.configure(text="Найдено: 0")
        self.stop_event.clear()
        self.worker = threading.Thread(target=self._scan_worker, args=(config,), daemon=True)
        self.worker.start()

        self._set_settings_state(False)
        self.toggle_btn.configure(text="Стоп", bootstyle="danger")
        self.status_lbl.configure(text="● Сканирование", bootstyle="warning")
        self.log_bus.write(f"Режим: {self.mode_var.get()}; timeout={config.timeout} с.")
        self.log_bus.write("Старт сканирования.")

    def stop_scan(self) -> None:
        self.stop_event.set()
        self.toggle_btn.configure(state="disabled")
        self.log_bus.write("Запрошена остановка.")

    def _watch_worker(self) -> None:
        if self.worker is not None and not self.worker.is_alive() and self.events.empty():
            self.worker = None
            self._set_settings_state(True)
            self.toggle_btn.configure(text="Старт", bootstyle="success", state="normal")
            self.status_lbl.configure(text="● Простой", bootstyle="secondary")
            if self.closing:
                self.destroy()
                return
        self.after(200, self._watch_worker)

    def _build_config(self) -> ScanConfig:
        port = self.port_var.get().strip()
        if not port:
            raise ValueError("Выберите COM порт.")
        baudrates = [value for value, var in self.baud_vars.items() if var.get()]
        parities = [value for value, var in self.parity_vars.items() if var.get()]
        stopbits = [value for value, var in self.stopbits_vars.items() if var.get()]
        functions = [value for value, var in self.function_vars.items() if var.get()]
        if not baudrates or not parities or not stopbits or not functions:
            raise ValueError("Нужно выбрать хотя бы один вариант в каждом блоке.")
        start_address = int(self.address_start_var.get())
        end_address = int(self.address_end_var.get())
        if start_address < 1 or end_address > 247 or start_address > end_address:
            raise ValueError("Диапазон адресов должен быть в пределах 1..247.")
        registers = parse_number_list(self.registers_var.get())
        if not registers:
            raise ValueError("Укажите хотя бы один регистр.")
        timeout = float(self.timeout_var.get())
        config = ScanConfig(
            port=port,
            baudrates=baudrates,
            parities=parities,
            stopbits=stopbits,
            addresses=list(range(start_address, end_address + 1)),
            registers=registers,
            functions=functions,
            timeout=timeout,
            discovery=self.mode_var.get() == "discovery",
            stop_on_first=self.mode_var.get() == "discovery" and self.first_var.get(),
        )
        validate_config(config)
        return config

    def _scan_worker(self, config: ScanConfig) -> None:
        last_update = 0.0
        last_progress = (0, 0)

        def progress(done, total):
            nonlocal last_update, last_progress
            last_progress = (done, total)
            now = time.monotonic()
            if now - last_update >= 0.1 or done == total:
                self.events.put(("progress", (done, total)))
                last_update = now

        try:
            scan_modbus(config, self.stop_event, self.log_bus.write, self._on_hit, progress)
        except Exception as exc:
            self.log_bus.write(f"Сканирование прервано: {exc}")
        else:
            self.log_bus.write("Сканирование завершено.")
        finally:
            if last_progress[1]:
                self.events.put(("progress", last_progress))

    def _on_hit(self, hit: ScanHit) -> None:
        self.events.put(("hit", hit))

    def _insert_hit(self, hit: ScanHit) -> None:
        value = f"EXC 0x{hit.value:02X}" if hit.is_exception else f"{hit.value} (0x{hit.value:04X})"
        item = self.tree.insert("", "end", values=(hit.baudrate, hit.parity, hit.stopbits, hit.address,
                                hit.function_code, hit.register, value, hit.response_hex),
                                tags=("exception",) if hit.is_exception else ())
        self.results[item] = hit
        self._hit_count += 1
        self.hits_lbl.configure(text=f"Ответов: {self._hit_count}")
        self.log_bus.write(f"{hit.baudrate}/8{hit.parity}{hit.stopbits} ID={hit.address} FC={hit.function_code} Reg={hit.register}: {value}")

    def _drain_logs(self) -> None:
        for _ in range(500):
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "hit":
                self._insert_hit(data)
            else:
                done, total = data
                self.progress.configure(maximum=total, value=done)
                self.progress_lbl.configure(text=f"{done:,} / {total:,}")
        for _ in range(500):
            try:
                line = self.log_bus.queue.get_nowait()
            except queue.Empty:
                break
            self.log_text.insert("end", line + "\n")
            self.log_text.see("end")
        self.after(100, self._drain_logs)

    def _on_close(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            self.closing = True
            self.stop_scan()
        else:
            self.destroy()


def main() -> int:
    ScannerApp().mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
