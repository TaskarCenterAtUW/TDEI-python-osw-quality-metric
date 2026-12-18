import os.path
import shutil
import time
import signal
from uuid import uuid4
from urllib.parse import urlparse

from python_ms_core import Core
from python_ms_core.core.queue.models.queue_message import QueueMessage
from dataclasses import asdict
from src.config import Config
from src.services.storage_service import StorageService
import logging
from src.models.quality_request import QualityRequest
from src.models.quality_response import QualityMetricResponse, ResponseData
from src.services.osw_qm_calculator_service import OswQmCalculator
import threading
from importlib.metadata import version

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("QualityMetricService")
logger.setLevel(logging.INFO)


class ServiceBusService:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self) -> None:

        # Keep Service Bus receiver and lock renewal in the parent process while
        # long-running formatting work runs in a Linux forked child process.
        os.environ["TOPIC_CALLBACK_EXECUTION_MODE"] = "process"
        os.environ["TOPIC_CALLBACK_PROCESS_START_METHOD"] = "fork"
        os.environ["TOPIC_CALLBACK_PROCESS_FALLBACK_MODE"] = "error"

        self.config = Config()
        self.core = Core()
        self.incoming_topic = self.core.get_topic(self.config.incoming_topic_name, self.config.max_concurrent_messages)
        self.outgoing_topic = self.core.get_topic(self.config.outgoing_topic_name)
        self.storage_service = StorageService(self.core)
        self._shutdown_triggered = threading.Event()
        self.listening_thread = threading.Thread(target=self.start_listening)
        # Start listening to the things
        # self.incoming_topic.subscribe(self.config.incoming_topic_subscription, self.handle_message)
        self.listening_thread.start()
        pass

    # def handle_message(self, msg: QueueMessage):
    #     # Logs and creates a thread for processing
    #     process_thread = threading.Thread(target=self.process_message, args=[msg])
    #     process_thread.start()

    def start_listening(self):
        renewal = getattr(self.incoming_topic, 'max_renewal_duration', None)
        renewal = renewal if isinstance(renewal, (int, float)) else 'unreported'
        logger.info(
            'Queue worker timing: python_ms_core=%s max_concurrent_messages=%s '
            'partition_count=%s reported_lock_renewal_limit_seconds=%s',
            version('python_ms_core'), self.config.max_concurrent_messages,
            self.config.partition_count, renewal,
        )
        self.incoming_topic.subscribe(
            self.config.incoming_topic_subscription,
            self.process_message,
            self.config.max_receivable_messages,
        )
        if self.config.max_receivable_messages > 0:
            logger.info('Listener finished processing available messages; stopping server/container.')
            self._stop_server_and_container(delay_seconds=5)

    def process_message(self, msg: QueueMessage):
        started = time.monotonic()
        outcome = 'failed'
        logger.info(f"Processing message {msg}")
        input_file_url = None
        download_folder = None
        try:
            try:
                logger.info(f"Processing message {msg.messageId}")
                # Parse the message
                quality_request = QualityRequest(messageType=msg.messageType,messageId=msg.messageId,data=msg.data)
                # Download the file
                input_file_url = quality_request.data.data_file
                parsed_url = urlparse(input_file_url)
                file_name = os.path.basename(parsed_url.path)
                attempt_id = uuid4().hex
                attempt_folder = os.path.join(self.config.get_download_folder(), attempt_id)
                # Only clean up a directory this attempt successfully created.
                os.makedirs(attempt_folder, exist_ok=False)
                download_folder = attempt_folder
                download_path = os.path.join(download_folder,file_name)
                self.storage_service.download_remote_file(input_file_url, download_path)
                logger.info(f'Downloaded file to {download_path}')
                # intersection file
                ixn_file_url = quality_request.data.sub_regions_file
                ixn_file_path = None
                if ixn_file_url is not None:
                    logger.info(f'Downloading intersection file {ixn_file_url}')
                    ixn_file_name = os.path.basename(ixn_file_url)
                    ixn_file_path = os.path.join(download_folder,ixn_file_name)
                    self.storage_service.download_remote_file(ixn_file_url, ixn_file_path)
                    # quality_request.data.intersectionFile = ixn_file_path

                # Process the file
                output_folder = os.path.join(download_folder,'qm')
                os.makedirs(output_folder,exist_ok=True)
                output_file_local_path = os.path.join(output_folder,'qm-output.zip')
                cores_to_use = self.config.partition_count
                qm_calculator = OswQmCalculator(
                    cores_to_use=cores_to_use,
                    intersection_distance=self.config.intersection_distance,
                    debug_intersection_polygons=self.config.debug_intersection_polygons,
                )
                algorithm_names = quality_request.data.algorithm.split(',')
                qm_calculator.calculate_quality_metric(download_path, algorithm_names,output_file_local_path,ixn_file_path)
                # Upload the file
                # Each delivery owns its output: retries neither overwrite a result
                # nor fail because an earlier attempt already uploaded the same blob.
                output_file_remote_path = (
                    f'{self.get_directory_path(input_file_url)}/'
                    f'qm-{quality_request.data.jobId}-{attempt_id}-output.zip'
                )
                output_file_url = self.storage_service.upload_local_file(output_file_local_path,output_file_remote_path)
                logger.info(f'Uploaded file to {output_file_url}')

                response_data = {
                    'status':'success',
                    'message':'Quality metrics calculated successfully',
                    'success':True,
                    'dataset_url':input_file_url,
                    'qm_dataset_url':output_file_url
                }
                response = QualityMetricResponse(
                    messageType=msg.messageType,
                    messageId=msg.messageId,
                    data=  response_data
                )
            except Exception as e:
                logger.error(f'Error processing message {msg.messageId} : {e}')
                response_data = {
                    'status':'failed',
                    'message':str(e),
                    'success':False,
                    'dataset_url':input_file_url,
                    'qm_dataset_url':None
                }
                response = QualityMetricResponse(
                    messageType=msg.messageType,
                    messageId=msg.messageId,
                    data=  response_data
                )
            # Publish outside the calculation-error handler. A delivery failure
            # must reach the queue worker, never become a false calculation failure.
            outcome = 'response_delivery_failed'
            self.send_response(response)
            outcome = 'success' if response.data.success else 'failed'
        finally:
            if download_folder is not None:
                try:
                    shutil.rmtree(download_folder)
                except OSError:
                    # A cleanup error must not hide a delivery failure or retry
                    # a job whose response has already been published.
                    logger.exception('Failed to clean up job files: %s', download_folder)
            logger.info('Message processing finished: message_id=%s status=%s elapsed_seconds=%.3f',
                        msg.messageId, outcome, time.monotonic() - started)

    def send_response(self, msg: QueueMessage):
        try:
            queue_message = QueueMessage.data_from({
                'messageId': msg.messageId,
                'messageType': msg.messageType,
                'data': asdict(msg.data)
            })
            self.core.get_topic(topic_name=self.config.outgoing_topic_name).publish(data=queue_message)
            logger.info(f"Publishing response for message {msg.messageId}")
        except Exception as e:
            logger.error(f'Failed to send response for message {msg.messageId} with error {e}')
            raise

    def get_directory_path(self, remote_url: str) -> str:
        # https://tdeisamplestorage.blob.core.windows.net/osw/test_upload/df/fff/500mb_file.zip
        # should give output test_upload/df/fff/
        parsed_url = urlparse(remote_url)
        dirname = os.path.dirname(parsed_url.path)
        folder_path = dirname.split('/')[2:]
        folder_path = '/'.join(folder_path)
        return folder_path

    def stop(self):
        self._stop_server_and_container()
        self.listening_thread.join(timeout=0)
        pass
    # def get_directory_path(self,remote_url:str)-> str:
    #     # https://tdeisamplestorage.blob.core.windows.net/osw/test_upload/500mb_file.zip
    #     # should give output test_upload
    #     parsed_url = urlparse(remote_url)
    #     file_name = os.path.basename(parsed_url.path)
    #     os.path.dirname(parsed_url.path)
    #     container = parsed_url.path.split('/')[1]
    #     folder_path = parsed_url.path.split('/')[2]
    #     return os.path.join(self.config.get_download_folder(),file_name)

    def _stop_server_and_container(self, delay_seconds: float = 0.0):
        """
        Attempt to gracefully stop the current process (stopping FastAPI/uvicorn and the Docker container).
        """
        logger.info('Gracefully stopping FastAPI/uvicorn and Docker container')
        if self._shutdown_triggered.is_set():
            logger.info('Server stop already in progress; skipping duplicate trigger.')
            return
        self._shutdown_triggered.set()
        logger.info('Server stop triggered; scheduling shutdown.')
        def _terminate():
            if delay_seconds:
                time.sleep(delay_seconds)
            try:
                logger.info('Sending SIGTERM to stop server/container.')
                os.kill(os.getpid(), signal.SIGTERM)
            except Exception as err:
                logger.warning(f'Error occurred while sending SIGTERM: {err}')
            finally:
                logger.info('Forcing process exit to stop server/container.')
                os._exit(0)

        threading.Thread(target=_terminate, daemon=True).start()
