import os, sys
sys.path.insert(0, os.path.join(os.environ['SITE_DIR'], 'cloud'))
import agenda_page
agenda_page.publish()
