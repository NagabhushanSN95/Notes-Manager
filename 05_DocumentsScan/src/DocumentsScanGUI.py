"""
Entry point for the DocumentsScan GUI application.
"""

import argparse
import datetime
import sys
import time
import traceback
from pathlib import Path

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


def main():
    args = parse_args()

    from PyQt6.QtWidgets import QApplication
    from SetupWindow import SetupWindow

    app = QApplication(sys.argv)
    app.setApplicationName('DocumentsScan')
    window = SetupWindow()
    window.show()
    sys.exit(app.exec())


def parse_args():
    parser = argparse.ArgumentParser(description='DocumentsScan — extract documents from a scanned PDF')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    return args


if __name__ == '__main__':
    print('Program started at ' + datetime.datetime.now().strftime('%d/%m/%Y %I:%M:%S %p'))
    start_time = time.time()
    try:
        main()
        run_result = 'Program completed successfully!'
    except Exception as e:
        print(e)
        traceback.print_exc()
        run_result = 'Error: ' + str(e)
    end_time = time.time()
    print('Program ended at ' + datetime.datetime.now().strftime('%d/%m/%Y %I:%M:%S %p'))
    print('Execution time: ' + str(datetime.timedelta(seconds=end_time - start_time)))
