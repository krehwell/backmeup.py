//! Store any file as a black/white 1080p video, and get it back.
//!
//! backmeupbyvid encode photos.zip photos.mp4
//! backmeupbyvid decode photos.mp4 photos.zip

use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{BufReader, BufWriter, Read, Write};
use std::process::{exit, Command, Stdio};
use std::time::{Duration, Instant};

const W: usize = 1920;
const H: usize = 1080;
const BLOCK: usize = 4;
const FPS: usize = 24;
const COLS: usize = W / BLOCK;
const ROWS: usize = H / BLOCK;
const FRAME_BYTES: usize = COLS * ROWS / 8; // 16200 bytes of data per frame
const HEADER: usize = 8 + 32; // file size (u64 BE) + sha256

fn die(msg: String) -> ! {
    eprintln!("{msg}");
    exit(1)
}

const SLOW: Duration = Duration::from_secs(5 * 60); // warn once when a job will take longer

struct Progress {
    total: u64,
    start: Instant,
    last: Instant,
    warned: bool,
}

impl Progress {
    fn new(total: u64) -> Self {
        let now = Instant::now();
        Progress { total, start: now, last: now, warned: false }
    }

    // Redraws at most once a second: "41.2%  270984/657694 frames  ~58m left"
    fn tick(&mut self, done: u64) {
        if self.last.elapsed() < Duration::from_secs(1) && done < self.total {
            return;
        }
        self.last = Instant::now();
        let spent = self.start.elapsed().as_secs_f64();
        let left = Duration::from_secs_f64(spent / done.max(1) as f64 * (self.total - done) as f64);
        if !self.warned && spent > 5.0 && left > SLOW {
            self.warned = true;
            eprintln!("\rheads up: this takes about {}, keep the terminal open", fmt(left));
        }
        let pct = done as f64 * 100.0 / self.total as f64;
        eprint!("\r\x1b[K{pct:.1}%  {done}/{} frames  ~{} left", self.total, fmt(left));
    }

    fn finish(&self) {
        eprintln!("\r\x1b[K{} frames in {}", self.total, fmt(self.start.elapsed()));
    }
}

fn fmt(d: Duration) -> String {
    let s = d.as_secs();
    match s {
        0..60 => format!("{s}s"),
        60..3600 => format!("{}m", s / 60),
        _ => format!("{}h{:02}m", s / 3600, s % 3600 / 60),
    }
}

fn sha256(path: &str) -> [u8; 32] {
    let mut f = File::open(path).unwrap_or_else(|e| die(format!("{path}: {e}")));
    let mut h = Sha256::new();
    std::io::copy(&mut f, &mut h).unwrap();
    h.finalize().into()
}

// Fill buf from r, return how many bytes were read (short only at EOF).
fn fill(r: &mut impl Read, buf: &mut [u8]) -> usize {
    let mut n = 0;
    while n < buf.len() {
        match r.read(&mut buf[n..]).unwrap() {
            0 => break,
            k => n += k,
        }
    }
    n
}

fn encode(src: &str, dst: &str) {
    let size = std::fs::metadata(src).unwrap_or_else(|e| die(format!("{src}: {e}"))).len();
    let total = (HEADER as u64 + size).div_ceil(FRAME_BYTES as u64);
    let mut ff = Command::new("ffmpeg")
        .args(["-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray"])
        .args(["-s", &format!("{W}x{H}"), "-r", &FPS.to_string(), "-i", "-"])
        .args(["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", dst])
        .stdin(Stdio::piped())
        .spawn()
        .unwrap_or_else(|e| die(format!("ffmpeg: {e}")));
    let mut out = BufWriter::new(ff.stdin.take().unwrap());
    let mut f = BufReader::new(File::open(src).unwrap());

    let mut data = vec![0u8; FRAME_BYTES];
    let mut img = vec![0u8; W * H];
    eprintln!("hashing {src}...");
    let hash = sha256(src);
    let mut bar = Progress::new(total);
    for i in 0..total {
        data.fill(0);
        let mut start = 0;
        if i == 0 {
            data[..8].copy_from_slice(&size.to_be_bytes());
            data[8..HEADER].copy_from_slice(&hash);
            start = HEADER;
        }
        fill(&mut f, &mut data[start..]);
        // 1 = black, 0 = white, each bit a BLOCK x BLOCK square
        for r in 0..ROWS {
            for c in 0..COLS {
                let bit = r * COLS + c;
                let v = if data[bit / 8] >> (7 - bit % 8) & 1 == 1 { 0 } else { 255 };
                for y in 0..BLOCK {
                    let row = (r * BLOCK + y) * W + c * BLOCK;
                    img[row..row + BLOCK].fill(v);
                }
            }
        }
        out.write_all(&img).unwrap_or_else(|e| die(format!("ffmpeg pipe: {e}")));
        bar.tick(i + 1);
    }
    drop(out);
    if !ff.wait().unwrap().success() {
        die("ffmpeg failed".into());
    }
    bar.finish();
    eprintln!("{dst}: {} of video", fmt(Duration::from_secs(total / FPS as u64)));
}

fn decode(src: &str, dst: &str) {
    let mut ff = Command::new("ffmpeg")
        .args(["-loglevel", "error", "-i", src, "-f", "rawvideo", "-pix_fmt", "gray"])
        .args(["-s", &format!("{W}x{H}"), "-"])
        .stdout(Stdio::piped())
        .spawn()
        .unwrap_or_else(|e| die(format!("ffmpeg: {e}")));
    let mut vid = BufReader::with_capacity(W * H, ff.stdout.take().unwrap());
    let mut out = BufWriter::new(File::create(dst).unwrap_or_else(|e| die(format!("{dst}: {e}"))));

    let mut img = vec![0u8; W * H];
    let mut data = vec![0u8; FRAME_BYTES];
    let (mut size, mut want, mut left) = (None, [0u8; 32], 0u64);
    let mut h = Sha256::new();
    let mut bar = Progress::new(1);
    let mut frames = 0;
    while fill(&mut vid, &mut img) == W * H {
        data.fill(0);
        for r in 0..ROWS {
            for c in 0..COLS {
                let mut sum = 0u32;
                for y in 0..BLOCK {
                    let row = (r * BLOCK + y) * W + c * BLOCK;
                    sum += img[row..row + BLOCK].iter().map(|&p| p as u32).sum::<u32>();
                }
                if sum < 128 * (BLOCK * BLOCK) as u32 {
                    let bit = r * COLS + c;
                    data[bit / 8] |= 1 << (7 - bit % 8);
                }
            }
        }
        let mut chunk = &data[..];
        if size.is_none() {
            let n = u64::from_be_bytes(data[..8].try_into().unwrap());
            want.copy_from_slice(&data[8..HEADER]);
            size = Some(n);
            bar = Progress::new((HEADER as u64 + n).div_ceil(FRAME_BYTES as u64));
            left = n;
            chunk = &data[HEADER..];
        }
        let chunk = &chunk[..chunk.len().min(left as usize)];
        out.write_all(chunk).unwrap();
        h.update(chunk);
        left -= chunk.len() as u64;
        frames += 1;
        bar.tick(frames);
        if left == 0 {
            bar.finish();
            break;
        }
    }
    let _ = ff.kill();
    out.flush().unwrap();
    let got: [u8; 32] = h.finalize().into();
    match size {
        Some(n) if left == 0 && got == want => eprintln!("ok: {dst}, {n} bytes, sha256 matches"),
        _ => die(format!("corrupt: {dst} does not match the original ({left} bytes missing or sha256 differs)")),
    }
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    match a.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        [_, "encode", src, dst] => encode(src, dst),
        [_, "decode", src, dst] => decode(src, dst),
        _ => die("usage:\n  backmeupbyvid encode <file> <video.mp4>\n  backmeupbyvid decode <video.mp4> <file>".into()),
    }
}
