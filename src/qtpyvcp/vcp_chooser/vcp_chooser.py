import logging
import os
import yaml
from importlib.metadata import entry_points

from PySide6.QtUiTools import QUiLoader
from PySide6.QtCore import (Qt, Slot, QFile)
from PySide6.QtWidgets import (QFileDialog,
                               QApplication,
                               QDialog,
                               QTreeWidgetItem,
                               QStyleFactory)

from qtpyvcp import TOP_DIR
from qtpyvcp.utilities.pyside_ui_loader import PySide6Ui

#from qtpyvcp.vcp_chooser.vcp_chooser_ui import Ui_Dialog

CHOOSER_DIR = os.path.abspath(os.path.dirname(__file__))

CUSTOM_VCP_DIR = os.path.expanduser('~/linuxcnc/vcps')
EXAMPLE_VCP_DIR = os.path.join(TOP_DIR, 'qtpyvcp_examples')

LOG = logging.getLogger(__name__)

class VCPChooser(QDialog):
    def __init__(self, opts):
        super(VCPChooser, self).__init__()

        file_path = os.path.join(os.path.dirname(__file__), 'vcp_chooser.ui')
        # ui_file = QFile(file_path)
        # ui_file.open(QFile.ReadOnly)
        #
        # loader = QUiLoader()
        # self.ui = loader.load(ui_file, self)

        #self.ui = Ui_Dialog()
        #self.ui.setupUi(self)
        form_class, base_class = PySide6Ui(file_path).load()
        self.ui = form_class()
        self.ui.setupUi(self)
        
        self.setAttribute(Qt.WA_DeleteOnClose, True)

        self.opts = opts
        self._vcp_data = {}

        self.selection = self.ui.vcpTreeView.selectionModel()
        eps = entry_points()

        # example VCP section
        category = QTreeWidgetItem(self.ui.vcpTreeView)
        category.setText(0, 'Example VCPs')
        category.setFlags(Qt.ItemFlag.ItemIsEnabled)

        # add example VCPs to the treeview
        example_vcps = eps.select(group='qtpyvcp.example_vcp')
        for entry_point in example_vcps:
            vcp_name = self.get_vcp_data(entry_point)
            if vcp_name is None:
                continue
            child = QTreeWidgetItem(category)
            child.setText(0, vcp_name)

        # test VCP section
        category = QTreeWidgetItem(self.ui.vcpTreeView)
        category.setText(0, 'Video Test VCPs')
        category.setFlags(Qt.ItemFlag.ItemIsEnabled)

        # add example VCPs to the treeview
        
        test_vcps = eps.select(group='qtpyvcp.test_vcp')
        for entry_point in test_vcps:
            vcp_name = self.get_vcp_data(entry_point)
            if vcp_name is None:
                continue
            child = QTreeWidgetItem(category)
            child.setText(0, vcp_name)


        # installed VCP section
        category = QTreeWidgetItem(self.ui.vcpTreeView)
        category.setText(0, 'Installed VCPs')
        category.setFlags(Qt.ItemFlag.ItemIsEnabled)
        category.setHidden(True)

        # add installed VCPs to the treeview
        vcps = eps.select(group='qtpyvcp.vcp')
        for entry_point in vcps:
            vcp_name = self.get_vcp_data(entry_point)
            if vcp_name is None:
                continue
            child = QTreeWidgetItem(category)
            child.setText(0, vcp_name)
            category.setHidden(False)

        if os.path.exists(CUSTOM_VCP_DIR):
            category = QTreeWidgetItem(self.ui.vcpTreeView)
            category.setText(0, 'Custom VCPs')
            category.setFlags(Qt.ItemFlag.ItemIsEnabled)
            for dir_name in os.listdir(CUSTOM_VCP_DIR):
                if not os.path.isdir(os.path.join(CUSTOM_VCP_DIR, dir_name)):
                    continue
                child = QTreeWidgetItem(category)
                child.setText(0, dir_name)

        self.ui.vcpTreeView.expandAll()
        self.ui.vcpTreeView.activated.connect(self.on_launchVCPButton_clicked)
        self.selection.selectionChanged.connect(self.on_selection_changed)

    def get_vcp_data(self, entry_point):
        try:
            vcp = entry_point.load()
        except Exception as e:
            LOG.warning("Skipping VCP entry point '%s': failed to load module: %s",
                        entry_point.name, e)
            return None

        vcp_config_file = getattr(vcp, 'VCP_CONFIG_FILE', None)
        if vcp_config_file is None:
            LOG.warning("Skipping VCP entry point '%s': module does not define VCP_CONFIG_FILE",
                        entry_point.name)
            return None

        vcp_data = {'entry_point_name': entry_point.name}
        if os.path.exists(vcp_config_file):
            with open(vcp_config_file, 'r') as fh:
                lines = fh.readlines()

            clean = []
            for line in lines:
                # clean jinja templating commands
                if line.strip().startswith('{%') or '{{' in line:
                    continue
                clean.append(line)

            config = yaml.load(''.join(clean), Loader=yaml.SafeLoader)
            if config is not None:
                vcp_data.update(config.get('vcp', {}))
            vcp_name = vcp_data.get('name', entry_point.name)
        else:
            vcp_name = entry_point.name

        self._vcp_data[vcp_name] = vcp_data

        return vcp_name

    def on_selection_changed(self):
        selection = self.selection.selectedRows()
        if selection == []:
            return

        vcp_data = self._vcp_data[selection[0].data()]

        desc = vcp_data.get('description', '')
        self.ui.vcpDescription.setText(desc)


    @Slot()
    def on_launchVCPButton_clicked(self):
        selection = self.selection.selectedRows()
        if selection == []:
            return
        vcp_name = selection[0].data()
        vcp = self._vcp_data[vcp_name].get('entry_point_name', '')

        self.opts.vcp = vcp
        self.accept()

    @Slot()
    def on_cancelButton_clicked(self):
        self.reject()

    @Slot()
    def on_fileButton_pressed(self):
        vcp_file = QFileDialog.getOpenFileName(self,
                              caption="Select VCP File",
                              directory=EXAMPLE_VCP_DIR,
                              filter='VCP Files (*.yml *.yaml *.ui);; All files (*)',
                              options=QFileDialog.DontUseNativeDialog)[0]

        if vcp_file != '':
            self.opts.vcp = vcp_file
            self.accept()

if __name__ == '__main__':
    import sys
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create('Windows'))
    launcher = VCPChooser()
    sys.exit(app.exec())
