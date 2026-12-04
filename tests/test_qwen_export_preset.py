"""Verify the Qwen preset through the export dialog and a saved image."""
import os
from pathlib import Path
from types import SimpleNamespace

from PIL import Image as PillowImage
from PySide6.QtCore import QSortFilterProxyModel, Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtTest import QTest

from dialogs.export_dialog import ExportDialog
from qt_test_helpers import APP, dispose_widget
from utils.enums import ExportFilter
from utils.image import Image
from utils.settings import DEFAULT_SETTINGS, Settings, settings
from utils.settings_widgets import SettingsComboBox


def test_migrated_qwen_preset_exports_its_preferred_size(tmp_path):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    input_path = tmp_path / 'photo.png'
    export_dir = tmp_path / 'export'
    export_dir.mkdir()
    dimensions = (1472, 1104)
    PillowImage.new('RGB', dimensions, '#426187').save(input_path)
    source = QStandardItemModel()
    item = QStandardItem()
    item.setData(Image(input_path, dimensions, ['blue jacket']), Qt.ItemDataRole.UserRole)
    source.appendRow(item)
    proxy = QSortFilterProxyModel()
    proxy.setSourceModel(source)
    browser = SimpleNamespace(
        proxy_image_list_model=proxy,
        list_view=SimpleNamespace(proxy_image_list_model=proxy),
    )

    saved_values = {key: settings.value(key) for key in settings.allKeys()}
    dialog = None
    try:
        for key, value in {
            'export_preset': 'Qwen',
            'export_bucket_res_size': 64,
            'export_resolution': 1328,
            'export_latent_size': 8,
            'export_preferred_sizes': '1328:1328, 1664:928, 1472:1104, 1584:1056',
            'export_filter': ExportFilter.FILTERED.value,
            'export_directory_path': str(export_dir),
            'directory_path': str(tmp_path),
            'export_format': DEFAULT_SETTINGS['export_format'],
            'export_keep_dir_structure': False,
        }.items():
            settings.setValue(key, value)
        settings.sync()
        reloaded = Settings()
        assert Path(reloaded.fileName()).resolve() == Path(settings.fileName()).resolve()
        assert reloaded.value('export_bucket_res_size', type=int) == 16
        reloaded.sync()

        dialog = ExportDialog(None, browser)
        dialog.show()
        APP.processEvents()
        assert dialog.bucket_res_size_spin_box.value() == 16
        preset = next(box for box in dialog.findChildren(SettingsComboBox)
                      if box.key == 'export_preset')
        preset.setCurrentText('SDXL, SD3, Flux')
        assert dialog.bucket_res_size_spin_box.value() == 64
        preset.setCurrentText('Qwen')
        assert dialog.bucket_res_size_spin_box.value() == 16
        assert dialog.export_button.isEnabled()
        QTest.mouseClick(dialog.export_button, Qt.MouseButton.LeftButton)

        with PillowImage.open(export_dir / input_path.name) as exported:
            assert exported.size == dimensions
        assert (export_dir / 'photo.txt').read_text(encoding='utf-8') == 'blue jacket'
    finally:
        if dialog is not None:
            dispose_widget(dialog)
        for key in settings.allKeys():
            if key not in saved_values:
                settings.remove(key)
        for key, value in saved_values.items():
            if settings.value(key) != value:
                settings.setValue(key, value)
