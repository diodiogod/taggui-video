"""Verify export presets through the dialog and the saved images."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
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


@pytest.mark.parametrize(('preset_name', 'resolution', 'sizes'), [
    ('Qwen', 1328, [(1472, 1104)]),
    ('Flux.2, Z Image', 1536, [
        (1536, 1536), (1728, 1344), (1728, 1296), (1872, 1248),
        (2048, 1152), (2016, 864), (1248, 1872),
    ]),
], ids=['qwen', 'flux2-z-image'])
def test_export_preset_preserves_preferred_sizes(tmp_path, preset_name, resolution, sizes):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    export_dir = tmp_path / 'export'
    export_dir.mkdir()
    source = QStandardItemModel()
    inputs = {}
    for width, height in sizes:
        input_path = tmp_path / f'photo-{width}x{height}.png'
        dimensions = (width, height)
        PillowImage.new('RGB', dimensions, '#426187').save(input_path)
        item = QStandardItem()
        item.setData(Image(input_path, dimensions, ['blue jacket']), Qt.ItemDataRole.UserRole)
        source.appendRow(item)
        inputs[input_path] = dimensions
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
        preset.setCurrentText(preset_name)
        assert dialog.resolution_spin_box.value() == resolution
        assert dialog.bucket_res_size_spin_box.value() == 16
        assert dialog.export_button.isEnabled()
        QTest.mouseClick(dialog.export_button, Qt.MouseButton.LeftButton)

        for input_path, dimensions in inputs.items():
            output = export_dir / input_path.name
            with PillowImage.open(output) as exported:
                assert exported.size == dimensions
            assert output.with_suffix('.txt').read_text(encoding='utf-8') == 'blue jacket'
    finally:
        if dialog is not None:
            dispose_widget(dialog)
        for key in settings.allKeys():
            if key not in saved_values:
                settings.remove(key)
        for key, value in saved_values.items():
            if settings.value(key) != value:
                settings.setValue(key, value)
