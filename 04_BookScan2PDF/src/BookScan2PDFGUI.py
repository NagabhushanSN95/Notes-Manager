"""
Entry point for the BookScan2PDF GUI application.

Initialises the QApplication, opens the Setup window, and hands control
to the Qt event loop.
"""

import argparse
import datetime
import sys
import time
import traceback
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from SetupWindow import SetupWindow

this_filepath = Path(__file__)
this_filename = this_filepath.stem
root_dirpath = this_filepath.parent.parent


def main():
    args = parse_args()
    app = QApplication(sys.argv)
    app.setApplicationName('BookScan2PDF')
    window = SetupWindow(verbose=args.verbose)
    window.show()
    sys.exit(app.exec())
    return


def parse_args():
    parser = argparse.ArgumentParser(description='BookScan2PDF GUI')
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
