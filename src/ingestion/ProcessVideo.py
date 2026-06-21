import os
from PIL import Image
import datetime
from moviepy import *
import moviepy as mp
import speech_recognition as sr
import sys
from pathlib import Path
import time
import uuid
import cv2
import subprocess
import warnings
import configparser
from tqdm import tqdm
from src.utils.subprocess_utils import run_hidden, Popen_hidden
from faster_whisper import WhisperModel
from src.ingestion.sama_updated import get_text_from_image
warnings.filterwarnings("ignore", category=FutureWarning, message=".*torch.load.*")
warnings.filterwarnings("ignore", category=UserWarning, message="FP16 is not supported on CPU")
warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*ffmpeg.*")
warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*ffprobe.*")

# Use bundled ffmpeg from imageio_ffmpeg if system ffmpeg not found
try:
    import imageio_ffmpeg
    _FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    _FFMPEG_PATH = "ffmpeg"  # fallback to system ffmpeg

# Set environment variables so pydub/moviepy subprocesses find ffmpeg
os.environ["FFMPEG_BINARY"] = _FFMPEG_PATH
os.environ["PATH"] = os.path.dirname(_FFMPEG_PATH) + os.pathsep + os.environ.get("PATH", "")

# Tell pydub and moviepy to use the same bundled ffmpeg
# Use ffmpeg itself as ffprobe fallback since imageio_ffmpeg only ships ffmpeg.exe
_FFPROBE_PATH = _FFMPEG_PATH.replace("ffmpeg", "ffprobe")
if not os.path.exists(_FFPROBE_PATH):
    _FFPROBE_PATH = _FFMPEG_PATH

try:
    from pydub import AudioSegment
    AudioSegment.converter = _FFMPEG_PATH
    AudioSegment.ffmpeg    = _FFMPEG_PATH
    AudioSegment.ffprobe   = _FFPROBE_PATH
except ImportError as e:
    print(f"Warning: pydub not available: {e}")

try:
    import moviepy.config as mpy_conf
    mpy_conf.FFMPEG_BINARY = _FFMPEG_PATH
except ImportError as e:
    print(f"Warning: moviepy not available: {e}")

# NOTE: whisper model path is read lazily inside _get_whisper_model() — NOT at module
# import time. This is critical because standalone_ko_generator._write_bundled_paths()
# rewrites CommonConfig.properties with the correct installed paths AFTER this module
# is first imported. Reading here would capture the stale dev-machine path.

_whisper_model: WhisperModel | None = None


def _get_whisper_model() -> WhisperModel:
    """Return a process-wide singleton WhisperModel, loading it on first call.

    Path is read fresh here (not at import time) so that _write_bundled_paths()
    in standalone_ko_generator.py has already updated CommonConfig.properties
    with the correct installed path before this runs.
    """
    global _whisper_model
    if _whisper_model is None:
        _cfg = configparser.ConfigParser()
        _cfg_path = Path(__file__).resolve().parent.parent.parent / "config" / "CommonConfig.properties"
        with open(str(_cfg_path), encoding="utf-8-sig") as _f:
            _cfg.read_file(_f)
        _raw = _cfg.get("Path", "whisper.model.path", fallback="./faster-whisper-base")
        # Resolve relative paths — faster-whisper rejects relative paths as invalid model IDs
        _model_path = (
            str(Path(_raw)) if Path(_raw).is_absolute()
            else str((Path(__file__).resolve().parent.parent / _raw).resolve())
        )
        _whisper_model = WhisperModel(_model_path, device="cpu", compute_type="int8")
    return _whisper_model


def convert_to_mp4(mkv_file, output_folder=None):
    """
    Convert MKV file to MP4 format.
    
    Args:
        mkv_file (str or Path): Path to input MKV file
        output_folder (str or Path, optional): Output folder path. If None, 
            creates MP4 in the same folder as input file
    
    Returns:
        tuple: (success: bool, message: str, output_path: Path)
    """
    try:
        # Convert input path to Path object
        input_path = Path(mkv_file)
        
        # Verify input file exists
        if not input_path.exists():
            return False, f"Input file not found: {input_path}", None
            
        # Determine output path
        if output_folder is None:
            # Use same directory as input file
            output_file = input_path.parent / f"{input_path.stem}.mp4"
        else:
            # Use specified output directory
            output_folder = Path(output_folder)
            output_folder.mkdir(parents=True, exist_ok=True)
            output_file = output_folder / f"{input_path.stem}.mp4"
        
        print(f"Converting {input_path.name} to MP4...")
        # Prepare ffmpeg command
        # command = [
        #     'ffmpeg',
        #     '-i', str(input_path),
        #     '-c:v', 'libx264',
        #     '-c:a', 'aac',
        #     '-strict', 'experimental',
        #     str(output_file)
        # ]
        command = [
            _FFMPEG_PATH,
            '-i', str(input_path),
            '-r', '30',
            '-vsync', 'cfr',
            '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2',  # Ensure even dimensions
            '-c:v', 'libx264',
            '-preset', 'veryfast',
            '-crf', '22',
            '-pix_fmt', 'yuv420p',
            '-c:a', 'aac',
            '-strict', 'experimental',
            str(output_file)
        ]

        result = run_hidden(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        
        if result.returncode == 0:
            print("Conversion successful")
            return True,"Conversion successful", result
        else:
            print("Error ::", result.stderr)
            return False, f"FFmpeg error: {result.stderr}", result
            
    except Exception as e:
        print(e)
        return False, f"Error during conversion: {str(e)}", None
    

def mkvf_to_mp4(input_path="./uploads/", output_path=None):
    """
    Convert all MKV files in the input directory to MP4 format.
    
    Args:
        input_path (str): Directory containing MKV files
        output_path (str): Directory for output MP4 files. If None, creates 'converted_videos' in input directory
        time_limit (tuple): Optional (start_seconds, end_seconds) for trimming videos
    
    Returns:
        list: Paths of successfully converted files
    """
    try:
        
        if output_path is None:
            output_path = input_path
        
        input_path = Path(input_path)
        output_path = Path(output_path)

        output_path.mkdir(parents=True, exist_ok=True)
        converted_files = []
        
        mkv_files = list(input_path.glob("*.mkv"))
        
        if not mkv_files:
            print(f"No MKV files found in {input_path}")
            return []
        
        for mkv_file in mkv_files:
            try:
                output_file = output_path / f"{mkv_file.stem}.mp4"
                _,_,result = convert_to_mp4(mkv_file)
                if result.returncode != 0:
                    raise RuntimeError(f"FFmpeg error: {result.stderr.decode()}") from None
            
                converted_files.append(output_file)
                print(f"Successfully converted {mkv_file.name}")
                
            except Exception as e:
                print(f"Error converting {mkv_file.name}: {str(e)}")
                continue
        
        return converted_files
    
    except Exception as e:
        print(f"Error in conversion process: {str(e)}")
        return []


def get_text_from_audio_(uploads_path,method = "whisper"):
    if method == 'whisper':
        print("loading model")
        model = _get_whisper_model()

        segments, info  = model.transcribe(str(uploads_path))
        
        print("Detected language '%s' with probability %f" % (info.language, info.language_probability))
        
        parts, parts_ts = [], []
        for segment in segments:
            parts.append(segment.text + " ")
            parts_ts.append(f"start_second: {segment.start}, end_second: {segment.end}, extracted text from image content: {segment.text}, ")
        return "".join(parts), "".join(parts_ts)
        
    else:
        r = sr.Recognizer()
        with sr.AudioFile(uploads_path) as source:
            data = r.record(source)
        text = r.recognize_google(data)
        
        return text, " "


from concurrent.futures import ThreadPoolExecutor

def split_audio(audio_path, chunk_length=100):
    """Split audio into chunks using ffmpeg directly — no pydub dependency."""
    base_dir  = Path(audio_path).parent
    base_name = Path(audio_path).stem

    # Get duration via ffmpeg
    result = run_hidden(
        [_FFMPEG_PATH, '-i', audio_path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    output = result.stderr.decode(errors='replace') + result.stdout.decode(errors='replace')
    duration_sec = 0
    for line in output.splitlines():
        if 'Duration' in line:
            try:
                t = line.split('Duration:')[1].split(',')[0].strip()
                h, m, s = t.split(':')
                duration_sec = int(h) * 3600 + int(m) * 60 + float(s)
            except Exception:
                pass
            break

    if duration_sec == 0:
        raise RuntimeError(f"Could not determine audio duration for: {audio_path}")

    print(f"[Audio] Duration: {duration_sec:.1f}s, chunk_length: {chunk_length}s")

    chunks = []
    start = 0
    idx   = 0
    while start < duration_sec:
        chunk_path = str(base_dir / f"{base_name}_chunk_{idx}.wav")
        run_hidden(
            [_FFMPEG_PATH, '-y', '-ss', str(start), '-t', str(chunk_length),
             '-i', audio_path, chunk_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if os.path.exists(chunk_path) and os.path.getsize(chunk_path) > 0:
            chunks.append((chunk_path, start))
        start += chunk_length
        idx   += 1

    print(f"[Audio] Created {len(chunks)} chunks")
    return chunks


def get_text_from_audio(audio_path, method="whisper", n_parallel_process=3):
    """
    Transcribe audio using a single shared WhisperModel across threads.

    faster-whisper is backed by CTranslate2, which releases the Python GIL
    during inference and is thread-safe for concurrent calls on the same
    model instance. This avoids loading n_parallel_process separate copies
    of the model into memory (the main cause of OOM errors with Pool).
    """
    try:
        print(f"[Audio] Extracting chunks from: {audio_path}")
        chunks = split_audio(audio_path)
        print(f"[Audio] Split into {len(chunks)} chunks")

        # Reuse the process-wide singleton — avoids reloading the model on every call
        model = _get_whisper_model()

        def _transcribe(args):
            chunk_path, offset = args
            segments, _ = model.transcribe(chunk_path)
            parts, parts_ts = [], []
            for seg in segments:
                adjusted_start = seg.start + offset
                adjusted_end   = seg.end   + offset
                parts.append(seg.text + " ")
                parts_ts.append(
                    f"start second: {int(adjusted_start)}, "
                    f"end second: {int(adjusted_end)}, "
                    f"content: {seg.text}, "
                )
            return "".join(parts), "".join(parts_ts)

        with ThreadPoolExecutor(max_workers=n_parallel_process) as executor:
            results = list(tqdm(executor.map(_transcribe, chunks), total=len(chunks)))

        # Clean up all chunk wav files after transcription
        for chunk_path, _ in chunks:
            try:
                if os.path.exists(chunk_path):
                    os.remove(chunk_path)
            except Exception:
                pass

        final_text           = "".join(t  for t,  _ in results)
        final_with_timestamps = "".join(ts for _,  ts in results)
        return final_text, final_with_timestamps

    except MemoryError as e:
        print("MemoryError: Insufficient memory while processing audio.")
        return "MEMORY_ERROR", None

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print("Unexpected error in get_text_from_audio:", str(e))
        print(tb)
        if "mkl_malloc" in str(e) or "heap out of memory" in str(e):
            print("Memory-related error: ", str(e))
            return "MEMORY_ERROR", None
        # Bubble up the actual error type/message so the GUI log shows the
        # real cause (whisper model load failure, ffmpeg not found, missing
        # CTranslate2 DLLs, etc.) instead of an opaque 'UNEXPECTED_ERROR'.
        return f"UNEXPECTED_ERROR: {type(e).__name__}: {str(e)[:300]}", None
'''
+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=
+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=
+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=+=
'''



def format_timestamp(seconds):
    """Convert seconds to HH:MM:SS format"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    seconds = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{seconds}"
    




def extract_frame_ffmpeg(video_path, timestamp, output_path):
    command = [
        _FFMPEG_PATH,
        "-y",
        "-ss", str(timestamp),
        "-i", video_path,
        "-frames:v", "1",
        "-q:v", "2",
        output_path
    ]
    run_hidden(command, check=True)
    
def create_screenshot(video_path, time_stamp_list, image_upload_path, ocr_method ,llm = None):

    ref_images_with_description = []
    cap = cv2.VideoCapture(video_path)
    fps = 30
    print("total frames",int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
    # print("time stamp","frame")
    for timestamp, desc in time_stamp_list: 
        frame_number = int(fps * int(float(timestamp.split(":")[0])))  
        # print(timestamp,frame_number) 
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)  
        ret, frame = cap.read() 
        try: 
            if ret:
                path = os.path.join(image_upload_path, f"temp__{uuid.uuid4().hex[:6]}.png")
                # from io import BytesIO
                cv2.imwrite(path, frame)
                
                # pil_img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                # buffer = BytesIO()
                # pil_img.save(buffer, format="PNG")
                # buffer.seek(0)
                desc = get_text_from_image(path, ocr_method=ocr_method, llm=llm, image_upload_path=image_upload_path)
                ref_images_with_description.append(desc)
            else:
                print("Failed to extract frame.")
            
        except Exception as e :
            print("Failed to extract frame.", e)
        finally:
            # 3. Delete the temp file
            if os.path.exists(path):
                os.remove(path)
                print(f"Deleted temp file: {path}")
            else:
                print(f"Temp file not found: {path}")
        # try:
        #     image_upload_path = os.path.abspath(image_upload_path)
        #     path = os.path.join(os.path.abspath(image_upload_path), "temp_frame.png")
        #     extract_frame_ffmpeg(video_path, int(float(timestamp.split(":")[0])), os.path.join(image_upload_path, "temp_frame.png"))
        #     # desc = get_text_from_image(path, ocr_method=ocr_method, llm=llm, image_upload_path=image_upload_path)
        #     ref_images_with_description.append(desc)
        # except Exception as e:
        #     print(e)
        #     raise Exception(e)
        
    # cap.release()
    
    return ref_images_with_description



# create_screenshot(r"C:\Users\SIVERMA\Documents\Experimenting\DOC2KO_API\uploads\4704d9d8b3ba4f95a4cd8b094be01058\video_.mp4",
#                   [("43",9), ("127",8), ("477",9)],image_upload_path=r"./4704d9d8b3ba4f95a4cd8b094be01058".replace("\\","/"),ocr_method="tesseract"
#             )


def get_audio_from_video(parent_folder, uploads_path, method="whisper"):
    video = None
    try:
        if not os.path.exists(uploads_path):
            raise FileNotFoundError(f"Input video not found: {uploads_path}")
    
        temp_dir = os.path.join(os.path.abspath(parent_folder) , "temp_audio")
        os.makedirs(temp_dir, exist_ok=True)

        try:
            
            # extract_audio(input_path=os.path.abspath(uploads_path), output_path=temp_audio_path)
            
            output_mp3_path = os.path.join(temp_dir, f"temp_audio_{int(time.time())}.mp3")
            command = [_FFMPEG_PATH, '-y', '-i', uploads_path, output_mp3_path]
            result = run_hidden(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode != 0 or not os.path.exists(output_mp3_path) or os.path.getsize(output_mp3_path) == 0:
                raise RuntimeError(f"ffmpeg failed to extract audio: {result.stderr.decode(errors='replace')[:300]}")

            return output_mp3_path
            
        except Exception as e:
            raise RuntimeError(f"Error processing audio: {str(e)}") from e
            
        finally:
            # model = None
            if video is not None:
                video.close()
            # try:
            #     if os.path.exists(temp_audio_path):
            #         os.remove(temp_audio_path)
            # except Exception as e:
            #     print(f"Warning: Failed to remove temporary audio file: {str(e)}")
                
    except Exception as e:
        print(f"[get_audio_from_video] Error: {str(e)}")
        import traceback
        traceback.print_exc()
        return None
    