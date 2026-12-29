import React, { useState, useRef, useEffect } from 'react';
import { 
  UploadCloud, 
  FileSpreadsheet, 
  Play, 
  Pause, 
  RotateCcw, 
  Trash2, 
  Download, 
  CheckCircle2, 
  XCircle, 
  Loader2, 
  Archive, 
  FileText, 
  Check, 
  AlertCircle, 
  Clock, 
  Volume2,
  ExternalLink,
  ChevronDown,
  ChevronUp
} from 'lucide-react';
import JSZip from 'jszip';
import { convertMedia, getJobStatus, getDownloadUrl, getZipDownloadUrl, getItemDownloadUrl } from '../api';
import { Capacitor } from '@capacitor/core';
import { Haptics, ImpactStyle } from '@capacitor/haptics';

export default function BatchConverter({ 
  platform = 'instagram', 
  theme = {}, 
  onPlatformChange,
  youtubeEnabled = true
}) {
  const [items, setItems] = useState([]);
  const [bitrate, setBitrate] = useState('192k');
  const [isProcessing, setIsProcessing] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const [autoDownload, setAutoDownload] = useState(false);
  const [activeItemIndex, setActiveItemIndex] = useState(null);
  const [isZipping, setIsZipping] = useState(false);
  const [zipProgressText, setZipProgressText] = useState('');
  const [pastedText, setPastedText] = useState('');
  const [showPasteBox, setShowPasteBox] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [globalError, setGlobalError] = useState(null);

  const fileInputRef = useRef(null);
  const isCancelledRef = useRef(false);
  const isPausedRef = useRef(false);

  useEffect(() => {
    isPausedRef.current = isPaused;
  }, [isPaused]);

  // Robust URL extraction from CSV or plain text
  const extractUrlsFromText = (text) => {
    if (!text || typeof text !== 'string') return [];
    
    // Split by newlines or commas
    const lines = text.split(/[\r\n]+/);
    const discoveredUrls = [];
    const urlRegex = /(https?:\/\/[^\s"',;<>]+)/gi;

    lines.forEach((line) => {
      const trimmed = line.trim();
      if (!trimmed) return;

      // Skip common CSV header line if present
      const lower = trimmed.toLowerCase();
      if (
        discoveredUrls.length === 0 && 
        (lower === 'url' || lower === 'urls' || lower === 'link' || lower === 'links' || lower.startsWith('url,') || lower.startsWith('url;'))
      ) {
        return;
      }

      // Find all URLs in line
      const matches = trimmed.match(urlRegex);
      if (matches) {
        matches.forEach((u) => {
          let clean = u.replace(/[,'"]+$/, '');
          if (clean && !discoveredUrls.includes(clean)) {
            discoveredUrls.push(clean);
          }
        });
      } else {
        // Handle plain line if someone just typed or pasted URL without http prefix
        if (trimmed.includes('instagram.com') || trimmed.includes('youtube.com') || trimmed.includes('youtu.be') || trimmed.includes('facebook.com')) {
          const withScheme = trimmed.startsWith('http') ? trimmed : `https://${trimmed}`;
          if (!discoveredUrls.includes(withScheme)) {
            discoveredUrls.push(withScheme);
          }
        }
      }
    });

    return discoveredUrls;
  };

  const handleAddUrls = (rawUrls) => {
    if (!rawUrls || rawUrls.length === 0) {
      setGlobalError('No valid URLs found. Make sure each line or column contains a valid media link.');
      return;
    }

    setGlobalError(null);
    const existingUrlSet = new Set(items.map((i) => i.url));
    const newItems = [];

    rawUrls.forEach((url) => {
      if (!existingUrlSet.has(url)) {
        newItems.push({
          id: `item-${Date.now()}-${Math.random().toString(36).substring(2, 9)}`,
          url,
          status: 'queued', // queued | processing | completed | failed
          progress: 0,
          currentStep: 'Queued',
          jobId: null,
          metadata: null,
          downloadUrl: null,
          error: null,
          attempts: 0
        });
      }
    });

    if (newItems.length === 0) {
      setGlobalError('All provided URLs are already in your batch list.');
      return;
    }

    setItems((prev) => [...prev, ...newItems]);
    setPastedText('');
    setShowPasteBox(false);
  };

  const handleFileUpload = (e) => {
    const file = e.target.files?.[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = (event) => {
      const content = event.target?.result;
      if (typeof content === 'string') {
        const urls = extractUrlsFromText(content);
        handleAddUrls(urls);
      }
    };
    reader.onerror = () => {
      setGlobalError('Failed to read the file. Please ensure it is a valid .csv or .txt file.');
    };
    reader.readAsText(file);
    // Reset file input so same file can be re-selected if needed
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  const handleDrop = (e) => {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer.files?.[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = (event) => {
      const content = event.target?.result;
      if (typeof content === 'string') {
        const urls = extractUrlsFromText(content);
        handleAddUrls(urls);
      }
    };
    reader.readAsText(file);
  };

  const downloadSampleCsv = () => {
    const sampleContent = `url\nhttps://www.instagram.com/reel/example1/\nhttps://www.instagram.com/reel/example2/\nhttps://www.instagram.com/reel/example3/\n`;
    const blob = new Blob([sampleContent], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', 'sample_instagram_urls.csv');
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  };

  // Convert a single item and poll for completion
  const processSingleItem = async (item) => {
    const lowerUrl = (item.url || '').toLowerCase();
    if (!youtubeEnabled && (lowerUrl.includes('youtube.com') || lowerUrl.includes('youtu.be'))) {
      throw new Error('YouTube is disabled on the live server. Run Localhost to enable YouTube.');
    }

    // 1. Submit conversion with audio_only=true (fast audio-only stream extraction)
    const response = await convertMedia(item.url, bitrate, platform, true);
    const jobId = response.job_id;

    // 2. Poll until completed or failed
    return new Promise((resolve, reject) => {
      const pollInterval = setInterval(async () => {
        if (isCancelledRef.current) {
          clearInterval(pollInterval);
          reject(new Error('Batch conversion stopped.'));
          return;
        }

        try {
          const data = await getJobStatus(jobId);
          
          setItems((prev) =>
            prev.map((it) => {
              if (it.id !== item.id) return it;
              return {
                ...it,
                progress: data.progress || 10,
                currentStep: data.current_step || 'Processing...',
                jobId: jobId
              };
            })
          );

          if (data.status === 'completed') {
            clearInterval(pollInterval);
            let dlUrl = data.download_url ? getDownloadUrl(jobId) : null;
            let resolvedMeta = data.metadata;
            if (!dlUrl && data.zip_download_url) {
              dlUrl = getZipDownloadUrl(jobId);
              resolvedMeta = {
                filename: data.post_metadata?.zip_filename || 'instagram_post.zip',
                file_size: data.post_metadata?.total_size || 'ZIP',
                duration: `${data.post_metadata?.item_count || data.media_items?.length || 0} items`,
              };
            } else if (!dlUrl && data.media_items?.length > 0) {
              const first = data.media_items[0];
              dlUrl = getItemDownloadUrl(jobId, first.index, false);
              resolvedMeta = {
                filename: first.filename,
                file_size: first.file_size || '',
                duration: first.media_type === 'video' ? (first.duration || 'Video') : 'Photo',
              };
            }
            resolve({
              metadata: resolvedMeta,
              downloadUrl: dlUrl,
              jobId
            });
          } else if (data.status === 'failed') {
            clearInterval(pollInterval);
            reject(new Error(data.error || 'Conversion failed.'));
          }
        } catch (err) {
          clearInterval(pollInterval);
          reject(err);
        }
      }, 1200);
    });
  };

  // Trigger browser download of an MP3 file
  const triggerFileDownload = (url, filename) => {
    if (!url) return;
    const a = document.createElement('a');
    a.href = url;
    a.download = filename || 'audio.mp3';
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  };

  // Main Sequential Queue Worker
  const runBatchProcessing = async () => {
    setIsProcessing(true);
    setIsPaused(false);
    isCancelledRef.current = false;
    isPausedRef.current = false;
    setGlobalError(null);

    // Find all queued or failed items
    while (!isCancelledRef.current) {
      // Check pause
      if (isPausedRef.current) {
        await new Promise((res) => setTimeout(res, 500));
        continue;
      }

      // Get current list of items to find next candidate
      let nextIndex = -1;
      setItems((latest) => {
        nextIndex = latest.findIndex((it) => it.status === 'queued');
        return latest;
      });

      // Small tick to ensure state resolved
      await new Promise((r) => setTimeout(r, 50));

      // Read state cleanly
      const currentQueue = await new Promise((res) => {
        setItems((current) => {
          res(current);
          return current;
        });
      });

      const targetIndex = currentQueue.findIndex((it) => it.status === 'queued');
      if (targetIndex === -1) {
        // All items completed or none queued
        break;
      }

      const currentItem = currentQueue[targetIndex];
      setActiveItemIndex(targetIndex);

      // Update item to processing
      setItems((prev) =>
        prev.map((it, idx) =>
          idx === targetIndex
            ? { ...it, status: 'processing', progress: 10, currentStep: 'Starting conversion...' }
            : it
        )
      );

      try {
        const result = await processSingleItem(currentItem);
        
        // Mark completed
        setItems((prev) =>
          prev.map((it, idx) =>
            idx === targetIndex
              ? {
                  ...it,
                  status: 'completed',
                  progress: 100,
                  currentStep: 'Done',
                  metadata: result.metadata,
                  downloadUrl: result.downloadUrl,
                  error: null
                }
              : it
          )
        );

        // Auto-download if enabled
        if (autoDownload && result.downloadUrl) {
          triggerFileDownload(result.downloadUrl, result.metadata?.filename || `audio_${targetIndex + 1}.mp3`);
        }

        // Haptic feedback on mobile if supported
        if (Capacitor.isNativePlatform()) {
          try {
            await Haptics.impact({ style: ImpactStyle.Light });
          } catch (_) {}
        }

      } catch (err) {
        // Mark failed
        setItems((prev) =>
          prev.map((it, idx) =>
            idx === targetIndex
              ? {
                  ...it,
                  status: 'failed',
                  progress: 0,
                  currentStep: 'Failed',
                  error: err.message || 'Conversion failed.'
                }
              : it
          )
        );
      }

      // Rest for 1s between items to prevent server throttle
      await new Promise((res) => setTimeout(res, 1000));
    }

    setIsProcessing(false);
    setActiveItemIndex(null);
  };

  const handleStop = () => {
    isCancelledRef.current = true;
    setIsProcessing(false);
    setIsPaused(false);
    setActiveItemIndex(null);
  };

  const handleRetryItem = (id) => {
    setItems((prev) =>
      prev.map((it) =>
        it.id === id
          ? {
              ...it,
              status: 'queued',
              progress: 0,
              currentStep: 'Queued for retry',
              error: null
            }
          : it
      )
    );
  };

  const handleRemoveItem = (id) => {
    setItems((prev) => prev.filter((it) => it.id !== id));
  };

  const handleClearAll = () => {
    if (isProcessing) {
      handleStop();
    }
    setItems([]);
    setGlobalError(null);
  };

  const handleClearCompleted = () => {
    setItems((prev) => prev.filter((it) => it.status !== 'completed'));
  };

  // Download All as ZIP using JSZip
  const handleDownloadAllZip = async () => {
    const completedItems = items.filter((it) => it.status === 'completed' && it.downloadUrl);
    if (completedItems.length === 0) {
      setGlobalError('No completed audio files to download.');
      return;
    }

    setIsZipping(true);
    setZipProgressText(`Preparing ${completedItems.length} audio file${completedItems.length > 1 ? 's' : ''}...`);

    try {
      const zip = new JSZip();
      const usedFilenames = new Set();

      for (let i = 0; i < completedItems.length; i++) {
        const item = completedItems[i];
        setZipProgressText(`Fetching audio ${i + 1} of ${completedItems.length}...`);

        // Fetch file as blob/arrayBuffer
        const response = await fetch(item.downloadUrl);
        if (!response.ok) {
          throw new Error(`Failed to fetch audio for ${item.url}`);
        }
        const blob = await response.blob();

        // Determine unique file name
        let filename = item.metadata?.filename || `instagram_audio_${i + 1}.mp3`;
        if (!filename.toLowerCase().endsWith('.mp3')) {
          filename += '.mp3';
        }
        // Deduplicate name if needed
        let safeName = filename;
        let counter = 1;
        while (usedFilenames.has(safeName)) {
          safeName = `${filename.replace(/\.mp3$/i, '')}_${counter}.mp3`;
          counter++;
        }
        usedFilenames.add(safeName);

        // Add file to ZIP
        zip.file(safeName, blob);
      }

      setZipProgressText('Compressing audio files into .ZIP archive...');
      const zipBlob = await zip.generateAsync(
        { 
          type: 'blob', 
          compression: 'DEFLATE', 
          compressionOptions: { level: 6 } 
        },
        (metadata) => {
          setZipProgressText(`Compressing ZIP: ${Math.round(metadata.percent)}%`);
        }
      );

      // Trigger ZIP download
      const timestamp = new Date().toISOString().slice(0, 10);
      const zipFilename = `Instagram_Audios_Batch_${timestamp}.zip`;
      const downloadUrl = URL.createObjectURL(zipBlob);
      const link = document.createElement('a');
      link.href = downloadUrl;
      link.download = zipFilename;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(downloadUrl);

      setZipProgressText('Done!');
      setTimeout(() => {
        setIsZipping(false);
        setZipProgressText('');
      }, 1500);

    } catch (err) {
      console.error('ZIP creation error:', err);
      setGlobalError(err.message || 'Failed to generate ZIP archive.');
      setIsZipping(false);
      setZipProgressText('');
    }
  };

  // Counts
  const completedCount = items.filter((i) => i.status === 'completed').length;
  const queuedCount = items.filter((i) => i.status === 'queued').length;
  const failedCount = items.filter((i) => i.status === 'failed').length;
  const totalCount = items.length;
  const overallPercent = totalCount > 0 ? Math.round((completedCount / totalCount) * 100) : 0;

  return (
    <div className="space-y-6">
      {/* CSV / File Upload Card */}
      <div className="p-6 rounded-2xl bg-slate-900/60 border border-slate-800/80 backdrop-blur-md">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
          <div className="flex items-center gap-2">
            <div className="p-2 rounded-xl bg-pink-500/10 border border-pink-500/20 text-pink-400">
              <FileSpreadsheet className="w-5 h-5" />
            </div>
            <div>
              <h3 className="text-base font-bold text-white">Batch Audio Converter</h3>
              <p className="text-xs text-slate-400">Upload a CSV / TXT file or paste multiple Instagram URLs</p>
            </div>
          </div>

          <button
            type="button"
            onClick={downloadSampleCsv}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700/80 text-xs font-medium text-slate-300 hover:text-white transition-colors border border-slate-700 self-start sm:self-auto cursor-pointer"
            title="Download an example CSV file template"
          >
            <Download className="w-3.5 h-3.5 text-pink-400" />
            <span>Sample CSV</span>
          </button>
        </div>

        {/* Dropzone */}
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={handleDrop}
          onClick={() => fileInputRef.current?.click()}
          className={`relative border-2 border-dashed rounded-2xl p-6 text-center cursor-pointer transition-all duration-300 ${
            dragOver
              ? 'border-pink-500 bg-pink-500/10 scale-[1.01]'
              : 'border-slate-700/80 hover:border-pink-500/60 bg-slate-950/40 hover:bg-slate-900/50'
          }`}
        >
          <input
            type="file"
            ref={fileInputRef}
            onChange={handleFileUpload}
            accept=".csv, .txt"
            className="hidden"
          />

          <div className="flex flex-col items-center justify-center gap-2">
            <div className="w-12 h-12 rounded-2xl bg-gradient-to-tr from-pink-500/20 to-purple-500/20 border border-pink-500/30 flex items-center justify-center text-pink-400 shadow-inner">
              <UploadCloud className="w-6 h-6 animate-pulse" />
            </div>
            <p className="text-sm font-semibold text-slate-200">
              Drop your <span className="text-pink-400">.CSV</span> or <span className="text-purple-400">.TXT</span> file here
            </p>
            <p className="text-xs text-slate-400">
              Supports CSV with <code className="text-pink-300 px-1 py-0.5 rounded bg-slate-800">url</code> column or plain list of links &bull; Click to browse
            </p>
          </div>
        </div>

        {/* Alternate: Paste Multiple URLs */}
        <div className="mt-4">
          <button
            type="button"
            onClick={() => setShowPasteBox(!showPasteBox)}
            className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-400 hover:text-pink-400 transition-colors cursor-pointer"
          >
            <FileText className="w-3.5 h-3.5" />
            <span>{showPasteBox ? 'Hide manual paste box' : 'Or paste multiple URLs manually (one per line)'}</span>
            {showPasteBox ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
          </button>

          {showPasteBox && (
            <div className="mt-3 space-y-2 animate-in fade-in duration-200">
              <textarea
                value={pastedText}
                onChange={(e) => setPastedText(e.target.value)}
                placeholder={"https://www.instagram.com/reel/Cxxxx/\nhttps://www.instagram.com/reel/Cyyyy/\nhttps://www.instagram.com/reel/Czzzz/"}
                rows={4}
                className="w-full px-3.5 py-2.5 rounded-xl bg-slate-950 border border-slate-700 focus:border-pink-500 focus:ring-1 focus:ring-pink-500 text-xs sm:text-sm text-slate-200 placeholder-slate-500 font-mono resize-y outline-none transition-all"
              />
              <div className="flex justify-end">
                <button
                  type="button"
                  onClick={() => handleAddUrls(extractUrlsFromText(pastedText))}
                  disabled={!pastedText.trim()}
                  className="px-4 py-2 rounded-xl bg-pink-600 hover:bg-pink-500 disabled:opacity-50 text-white text-xs font-bold transition-all shadow-md shadow-pink-600/20 cursor-pointer"
                >
                  Add URLs to Batch
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Global Error Banner */}
      {globalError && (
        <div className="p-4 bg-red-950/50 border border-red-800/80 rounded-xl text-xs sm:text-sm text-red-200 flex items-start justify-between gap-3 animate-in fade-in">
          <div className="flex items-start gap-2.5">
            <AlertCircle className="w-4 h-4 text-red-400 shrink-0 mt-0.5" />
            <span>{globalError}</span>
          </div>
          <button
            type="button"
            onClick={() => setGlobalError(null)}
            className="text-red-400 hover:text-white text-xs underline cursor-pointer"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Queue Options & Controls Bar (when items are loaded) */}
      {items.length > 0 && (
        <div className="space-y-4">
          {/* Settings Row: Bitrate + Auto Download */}
          <div className="flex flex-wrap items-center justify-between gap-4 p-4 rounded-xl bg-slate-900/50 border border-slate-800">
            {/* Bitrate Selector */}
            <div className="flex items-center gap-2">
              <span className="text-xs font-medium text-slate-400">Audio Quality:</span>
              <div className="flex items-center gap-1">
                {['128k', '192k', '320k'].map((rate) => (
                  <button
                    key={rate}
                    type="button"
                    onClick={() => setBitrate(rate)}
                    disabled={isProcessing}
                    className={`px-2.5 py-1 rounded-lg text-xs font-bold transition-all cursor-pointer ${
                      bitrate === rate
                        ? 'bg-pink-500 text-white shadow-sm'
                        : 'bg-slate-800 text-slate-300 hover:bg-slate-700 hover:text-white'
                    }`}
                  >
                    {rate}
                  </button>
                ))}
              </div>
            </div>

            {/* Auto-download Toggle */}
            <label className="flex items-center gap-2 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={autoDownload}
                onChange={(e) => setAutoDownload(e.target.checked)}
                className="w-4 h-4 rounded text-pink-600 bg-slate-800 border-slate-700 focus:ring-pink-500"
              />
              <span className="text-xs font-medium text-slate-300">Auto-download MP3 as each completes</span>
            </label>
          </div>

          {/* Action Buttons & Progress Bar */}
          <div className="p-4 rounded-2xl bg-slate-900/70 border border-slate-800 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              {/* Left Action Buttons */}
              <div className="flex items-center gap-2">
                {!isProcessing ? (
                  <button
                    type="button"
                    onClick={runBatchProcessing}
                    disabled={queuedCount === 0}
                    className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-gradient-to-r from-pink-500 to-rose-600 hover:from-pink-600 hover:to-rose-700 disabled:opacity-50 text-white font-bold text-xs sm:text-sm shadow-lg shadow-pink-500/25 transition-all cursor-pointer"
                  >
                    <Play className="w-4 h-4 fill-white" />
                    <span>Start Batch ({queuedCount} Ready)</span>
                  </button>
                ) : (
                  <>
                    <button
                      type="button"
                      onClick={() => setIsPaused(!isPaused)}
                      className={`inline-flex items-center gap-2 px-4 py-2.5 rounded-xl font-bold text-xs sm:text-sm transition-all cursor-pointer ${
                        isPaused
                          ? 'bg-emerald-600 hover:bg-emerald-500 text-white'
                          : 'bg-amber-600 hover:bg-amber-500 text-white'
                      }`}
                    >
                      {isPaused ? <Play className="w-4 h-4 fill-white" /> : <Pause className="w-4 h-4" />}
                      <span>{isPaused ? 'Resume' : 'Pause'}</span>
                    </button>

                    <button
                      type="button"
                      onClick={handleStop}
                      className="inline-flex items-center gap-1.5 px-3.5 py-2.5 rounded-xl bg-red-600/80 hover:bg-red-600 text-white font-bold text-xs sm:text-sm transition-all cursor-pointer"
                    >
                      <XCircle className="w-4 h-4" />
                      <span>Stop</span>
                    </button>
                  </>
                )}
              </div>

              {/* Download All as ZIP Button (Glowing when completed items exist) */}
              <div className="flex items-center gap-2">
                {completedCount > 0 && (
                  <button
                    type="button"
                    onClick={handleDownloadAllZip}
                    disabled={isZipping}
                    className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-gradient-to-r from-emerald-500 to-teal-600 hover:from-emerald-600 hover:to-teal-700 text-white font-bold text-xs sm:text-sm shadow-lg shadow-emerald-500/25 transition-all cursor-pointer animate-pulse"
                    title="Package and download all completed MP3 audio files into a single .ZIP file"
                  >
                    {isZipping ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <Archive className="w-4 h-4" />
                    )}
                    <span>Download All as ZIP ({completedCount})</span>
                  </button>
                )}

                {/* Clear options */}
                <button
                  type="button"
                  onClick={handleClearAll}
                  disabled={isProcessing}
                  className="p-2.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-red-400 transition-colors border border-slate-700 cursor-pointer"
                  title="Clear all URLs"
                >
                  <Trash2 className="w-4 h-4" />
                </button>
              </div>
            </div>

            {/* Overall Progress Stats */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs text-slate-400">
                <span className="font-semibold text-slate-300">
                  Overall Batch Progress: {completedCount} / {totalCount} completed
                  {failedCount > 0 && ` (${failedCount} failed)`}
                </span>
                <span className="font-mono text-pink-400 font-bold">{overallPercent}%</span>
              </div>
              <div className="w-full h-2.5 bg-slate-800 rounded-full overflow-hidden p-0.5">
                <div
                  className="h-full bg-gradient-to-r from-pink-500 via-purple-500 to-emerald-400 rounded-full transition-all duration-500"
                  style={{ width: `${overallPercent}%` }}
                />
              </div>
            </div>

            {/* ZIP Progress Indicator */}
            {isZipping && (
              <div className="p-3 bg-emerald-950/40 border border-emerald-800/80 rounded-xl text-xs text-emerald-200 flex items-center gap-2.5 animate-in fade-in">
                <Loader2 className="w-4 h-4 animate-spin text-emerald-400 shrink-0" />
                <span className="font-medium">{zipProgressText || 'Generating ZIP archive...'}</span>
              </div>
            )}
          </div>

          {/* Queue Items List */}
          <div className="space-y-2.5 max-h-[460px] overflow-y-auto pr-1">
            {items.map((item, index) => {
              const isItemActive = item.status === 'processing';
              const isItemDone = item.status === 'completed';
              const isItemFailed = item.status === 'failed';

              return (
                <div
                  key={item.id}
                  className={`p-3.5 rounded-xl border transition-all ${
                    isItemActive
                      ? 'bg-slate-900 border-pink-500/60 shadow-md shadow-pink-500/10'
                      : isItemDone
                      ? 'bg-slate-900/60 border-emerald-500/30'
                      : isItemFailed
                      ? 'bg-slate-900/60 border-red-500/30'
                      : 'bg-slate-900/40 border-slate-800/70'
                  }`}
                >
                  <div className="flex items-center justify-between gap-3">
                    {/* Index & URL Info */}
                    <div className="flex items-center gap-2.5 min-w-0 flex-1">
                      <span className="text-xs font-bold text-slate-500 w-5 shrink-0 text-right">
                        #{index + 1}
                      </span>

                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <p className="text-xs sm:text-sm font-semibold text-slate-200 truncate">
                            {item.metadata?.title || item.metadata?.filename || item.url}
                          </p>
                          <a
                            href={item.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-slate-500 hover:text-slate-300 shrink-0"
                            title="Open original URL"
                          >
                            <ExternalLink className="w-3 h-3" />
                          </a>
                        </div>

                        {/* Audio track warning if user pasted an audio collection page */}
                        {item.url && (item.url.includes('/reels/audio/') || item.url.includes('/audio/')) && (
                          <p className="text-[11px] text-purple-300 mt-1">
                            🎵 Audio track page. Instagram requires an individual Reel link (<span className="text-purple-200 font-mono">/reel/...</span>) using this sound.
                          </p>
                        )}

                        {/* Extra metadata line if completed */}
                        {isItemDone && item.metadata && (
                          <div className="flex items-center gap-3 mt-1 text-[11px] text-slate-400">
                            {item.metadata.duration && (
                              <span className="flex items-center gap-1">
                                <Clock className="w-3 h-3 text-slate-500" />
                                {item.metadata.duration}
                              </span>
                            )}
                            {item.metadata.file_size && (
                              <span className="flex items-center gap-1">
                                <Volume2 className="w-3 h-3 text-slate-500" />
                                {item.metadata.file_size} ({item.metadata.bitrate || bitrate})
                              </span>
                            )}
                          </div>
                        )}

                        {/* Error info if failed */}
                        {isItemFailed && item.error && (
                          <p className="text-[11px] text-red-400 mt-0.5 truncate">{item.error}</p>
                        )}
                      </div>
                    </div>

                    {/* Status Badge & Actions */}
                    <div className="flex items-center gap-2 shrink-0">
                      {item.status === 'queued' && (
                        <span className="px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700 text-[10px] font-semibold text-slate-400">
                          Queued
                        </span>
                      )}

                      {isItemActive && (
                        <div className="flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-pink-500/10 border border-pink-500/30 text-[10px] font-semibold text-pink-400">
                          <Loader2 className="w-3 h-3 animate-spin" />
                          <span>{item.progress}%</span>
                        </div>
                      )}

                      {isItemDone && (
                        <span className="flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/10 border border-emerald-500/30 text-[10px] font-semibold text-emerald-400">
                          <CheckCircle2 className="w-3 h-3" />
                          <span>Ready</span>
                        </span>
                      )}

                      {isItemFailed && (
                        <span className="flex items-center gap-1 px-2 py-0.5 rounded-full bg-red-500/10 border border-red-500/30 text-[10px] font-semibold text-red-400">
                          <XCircle className="w-3 h-3" />
                          <span>Failed</span>
                        </span>
                      )}

                      {/* Download Individual MP3 */}
                      {isItemDone && item.downloadUrl && (
                        <button
                          type="button"
                          onClick={() => triggerFileDownload(item.downloadUrl, item.metadata?.filename || `audio_${index + 1}.mp3`)}
                          className="p-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold shadow-sm transition-all cursor-pointer"
                          title="Download this MP3"
                        >
                          <Download className="w-3.5 h-3.5" />
                        </button>
                      )}

                      {/* Retry Single Item */}
                      {isItemFailed && !isProcessing && (
                        <button
                          type="button"
                          onClick={() => handleRetryItem(item.id)}
                          className="p-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white text-xs transition-colors cursor-pointer"
                          title="Retry this item"
                        >
                          <RotateCcw className="w-3.5 h-3.5" />
                        </button>
                      )}

                      {/* Delete Item (when not processing) */}
                      {!isProcessing && (
                        <button
                          type="button"
                          onClick={() => handleRemoveItem(item.id)}
                          className="p-1.5 rounded-lg hover:bg-slate-800 text-slate-500 hover:text-red-400 transition-colors cursor-pointer"
                          title="Remove item"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Active Processing Progress Bar */}
                  {isItemActive && (
                    <div className="mt-2.5 pt-2 border-t border-slate-800 space-y-1">
                      <div className="flex justify-between text-[11px] text-slate-400">
                        <span className="text-pink-300">{item.currentStep}</span>
                        <span className="font-mono text-pink-400">{item.progress}%</span>
                      </div>
                      <div className="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden">
                        <div
                          className="h-full bg-pink-500 rounded-full transition-all duration-300"
                          style={{ width: `${item.progress}%` }}
                        />
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
