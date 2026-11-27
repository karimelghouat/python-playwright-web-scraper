import logging
import os
import stat
import sys
from logging.handlers import RotatingFileHandler
from colorama import init, Fore, Style

# Initialize colorama
init(autoreset=True)

class ColoredFormatter(logging.Formatter):
    """Custom logging formatter to add colors to console output."""
    
    COLORS = {
        logging.DEBUG: Fore.CYAN,
        logging.INFO: Fore.GREEN,
        logging.WARNING: Fore.YELLOW,
        logging.ERROR: Fore.RED,
        logging.CRITICAL: Fore.RED + Style.BRIGHT
    }

    def format(self, record):
        log_fmt = f"%(asctime)s - %(levelname)s - %(message)s"
        color = self.COLORS.get(record.levelno, '')
        
        formatter = logging.Formatter(log_fmt)
        formatted_message = formatter.format(record)
        
        return f"{color}{formatted_message}{Style.RESET_ALL}"

def setup_logger(name="PinterestAutomation", log_file="logs/automation.log"):
    """
    Sets up a logger that outputs to both a file and the console.
    Ensures logs directory exists.
    """
    # Create logs directory if it doesn't exist
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    
    # Prevent adding handlers multiple times if instantiated again
    if not logger.handlers:
        # File Handler (no colors) — rotates at 10MB, keeps 5 backups, instead
        # of growing forever (this file holds request/response detail that
        # can be sensitive, so it's also created owner-only below).
        file_handler = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5)
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)

        try:
            os.chmod(log_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        
        # Console Handler (with colors)
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(ColoredFormatter())
        
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)
        
    return logger

# Default logger instance
logger = setup_logger()
