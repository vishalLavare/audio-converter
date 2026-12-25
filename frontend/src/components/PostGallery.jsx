import React, { useState, useEffect } from 'react';
import {
  CheckCircle2,
  Download,
  Archive,
  Image as ImageIcon,
  Video,
  ChevronLeft,
  ChevronRight,
  X,
  Loader2,
  Share2,
  Maximize2,
  ChevronDown,
  ChevronUp,
} from 'lucide-react';
import { InstagramIcon } from './BrandIcons';
import { getItemDownloadUrl } from '../api';
import { Capacitor } from '@capacitor/core';
import { Share } from '@capacitor/share';
import { Filesystem, Directory } from '@capacitor/filesystem';
import { Haptics, ImpactStyle } from '@capacitor/haptics';

export default function PostGallery({
  jobId,
  mediaItems = [],
  postMetadata = null,
  zipDownloadUrl = null,
  onReset,
}) {
  const [downloadingKey, setDownloadingKey] = useState(null);
  const [lightboxIndex, setLightboxIndex] = useState(null);
  const [showFullCaption, setShowFullCaption] = useState(false);

  const isNative = Capacitor.isNativePlatform();
  const itemCount = mediaItems.length;
  const imageCount = postMetadata?.image_count ?? mediaItems.filter((i) => i.media_type === 'image').length;
  const videoCount = postMetadata?.video_count ?? mediaItems.filter((i) => i.media_type === 'video').length;
  const caption = postMetadata?.caption || '';
  const channel = postMetadata?.channel || postMetadata?.uploader || '';
  const totalSize = postMetadata?.total_size || '';
  const zipFilename = postMetadata?.zip_filename || 'instagram_post.zip';

  const summaryParts = [];
  if (imageCount > 0) summaryParts.push(`${imageCount} ${imageCount === 1 ? 'Photo' : 'Photos'}`);
  if (videoCount > 0) summaryParts.push(`${videoCount} ${videoCount === 1 ? 'Video' : 'Videos'}`);
  const summaryLabel = summaryParts.join(' · ') || `${itemCount} ${itemCount === 1 ? 'Item' : 'Items'}`;

  useEffect(() => {
    if (lightboxIndex === null) return;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') setLightboxIndex(null);
      if (e.key === 'ArrowRight') {
        setLightboxIndex((prev) => (prev + 1) % itemCount);
      }
      if (e.key === 'ArrowLeft') {
        setLightboxIndex((prev) => (prev - 1 + itemCount) % itemCount);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [lightboxIndex, itemCount]);

  const triggerHaptic = async () => {
    try {
      if (isNative) {
        await Haptics.impact({ style: ImpactStyle.Medium });
      }
    } catch {
      // Optional feedback
    }
  };

  const handleNativeSaveOrShare = async (url, filename, key) => {
    await triggerHaptic();
    if (!isNative) return;

    setDownloadingKey(key);
    try {
      const response = await fetch(url);
      const blob = await response.blob();
      const base64Data = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onloadend = () => resolve(reader.result.split(',')[1]);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });

      const savedFile = await Filesystem.writeFile({
        path: filename,
        data: base64Data,
        directory: Directory.Cache,
      });

      await Share.share({
        title: filename,
        text: 'Exported from Universal Media Downloader',
        url: savedFile.uri,
        dialogTitle: `Save or Share ${filename}`,
      });
    } catch (err) {
      console.warn('Native save/share fallback:', err);
      window.open(url, '_blank');
    } finally {
      setDownloadingKey(null);
    }
  };

  const handleDownloadClick = (e, url, filename, key) => {
    if (isNative) {
      e.preventDefault();
      handleNativeSaveOrShare(url, filename, key);
    } else {
      triggerHaptic();
    }
  };

  const activeLightboxItem = lightboxIndex !== null ? mediaItems[lightboxIndex] : null;

  return (
    <div className="rounded-2xl border border-emerald-500/30 bg-emerald-950/10 p-5 space-y-4 backdrop-blur-md">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-slate-800">
        <div className="flex items-center gap-2">
          <CheckCircle2 className="w-5 h-5 text-emerald-400 shrink-0" />
          <span className="font-bold text-sm text-emerald-300">
            Instagram Post Ready
          </span>
          <span className="px-2 py-0.5 rounded-full bg-pink-500/15 border border-pink-500/30 text-[11px] font-semibold text-pink-300">
            {summaryLabel}
          </span>
        </div>
        <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-slate-800/80 border border-slate-700/80 text-xs text-slate-300">
          <InstagramIcon className="w-3.5 h-3.5" />
          <span>{channel ? `@${channel.replace(/^@/, '')}` : 'Instagram'}</span>
        </div>
      </div>

      {/* Optional Caption */}
      {caption && (
        <div className="p-3 bg-slate-900/75 rounded-xl border border-slate-800 text-xs text-slate-300 space-y-1">
          <p className={showFullCaption ? 'whitespace-pre-wrap leading-relaxed' : 'line-clamp-2 leading-relaxed'}>
            {caption}
          </p>
          {caption.length > 140 && (
            <button
              type="button"
              onClick={() => setShowFullCaption((v) => !v)}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-pink-400 hover:text-pink-300 cursor-pointer"
            >
              {showFullCaption ? (
                <>
                  Show less <ChevronUp className="w-3 h-3" />
                </>
              ) : (
                <>
                  Show more <ChevronDown className="w-3 h-3" />
                </>
              )}
            </button>
          )}
        </div>
      )}

      {/* Primary Download All (ZIP) button for carousel posts */}
      {zipDownloadUrl && itemCount > 1 && (
        <a
          href={zipDownloadUrl}
          download={zipFilename}
          onClick={(e) => handleDownloadClick(e, zipDownloadUrl, zipFilename, 'zip')}
          id="download-all-zip-button"
          className="w-full py-3.5 px-4 instagram-gradient hover:opacity-95 text-white font-bold rounded-xl shadow-lg shadow-pink-500/20 flex items-center justify-center gap-2 transition-all transform active:scale-[0.99] text-sm cursor-pointer"
        >
          {downloadingKey === 'zip' ? (
            <Loader2 className="w-4 h-4 animate-spin" />
          ) : isNative ? (
            <Share2 className="w-4 h-4" />
          ) : (
            <Archive className="w-4 h-4" />
          )}
          <span>
            {downloadingKey === 'zip'
              ? 'Preparing ZIP...'
              : isNative
              ? `Save / Share All ${itemCount} Items (ZIP)`
              : `Download All ${itemCount} Items (ZIP)`}
          </span>
          {totalSize && (
            <span className="text-[11px] font-normal opacity-90 px-1.5 py-0.5 rounded bg-black/25">
              {totalSize}
            </span>
          )}
        </a>
      )}

      {/* Media Preview Grid */}
      <div
        className={`grid gap-3 ${
          itemCount === 1 ? 'grid-cols-1' : 'grid-cols-2 sm:grid-cols-3'
        }`}
      >
        {mediaItems.map((item, idx) => {
          const previewUrl = getItemDownloadUrl(jobId, item.index, true);
          const dlUrl = getItemDownloadUrl(jobId, item.index, false);
          const isVideo = item.media_type === 'video';
          const key = `item-${item.index}`;

          return (
            <div
              key={item.index}
              className="group relative rounded-xl overflow-hidden bg-slate-900/90 border border-slate-800 flex flex-col"
            >
              {/* Preview Frame */}
              <div
                className={`relative bg-black overflow-hidden ${
                  itemCount === 1 ? 'max-h-[420px] flex items-center justify-center' : 'aspect-square'
                }`}
              >
                {isVideo ? (
                  <video
                    src={previewUrl}
                    controls
                    playsInline
                    preload="metadata"
                    className={`w-full h-full ${itemCount === 1 ? 'max-h-[420px] object-contain' : 'object-cover'}`}
                  />
                ) : (
                  <button
                    type="button"
                    onClick={() => setLightboxIndex(idx)}
                    className="w-full h-full block relative cursor-zoom-in"
                    title="View full size"
                  >
                    <img
                      src={previewUrl}
                      alt={item.filename}
                      loading="lazy"
                      className={`w-full h-full transition-transform duration-300 group-hover:scale-[1.03] ${
                        itemCount === 1 ? 'max-h-[420px] object-contain mx-auto' : 'object-cover'
                      }`}
                    />
                    <span className="opacity-0 group-hover:opacity-100 transition-opacity absolute inset-0 bg-black/25 flex items-center justify-center pointer-events-none">
                      <span className="p-2 rounded-full bg-black/60 text-white backdrop-blur-sm">
                        <Maximize2 className="w-4 h-4" />
                      </span>
                    </span>
                  </button>
                )}

                {/* Index & Type Badges */}
                <div className="absolute top-2 left-2 flex items-center gap-1 pointer-events-none">
                  {itemCount > 1 && (
                    <span className="px-1.5 py-0.5 rounded-md bg-black/70 backdrop-blur-sm text-[10px] font-bold text-white">
                      {item.index}/{itemCount}
                    </span>
                  )}
                  <span className="px-1.5 py-0.5 rounded-md bg-black/70 backdrop-blur-sm text-[10px] font-semibold text-slate-200 inline-flex items-center gap-1">
                    {isVideo ? (
                      <>
                        <Video className="w-2.5 h-2.5 text-purple-300" />
                        {item.duration || 'Video'}
                      </>
                    ) : (
                      <>
                        <ImageIcon className="w-2.5 h-2.5 text-pink-300" />
                        Photo
                      </>
                    )}
                  </span>
                </div>
              </div>

              {/* Card Footer Download Button */}
              <div className="p-2 flex items-center justify-between gap-2 bg-slate-900/95 border-t border-slate-800/80">
                <span className="text-[11px] text-slate-400 truncate">
                  {item.file_size || (isVideo ? 'MP4' : 'JPG')}
                </span>
                <a
                  href={dlUrl}
                  download={item.filename}
                  onClick={(e) => handleDownloadClick(e, dlUrl, item.filename, key)}
                  className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-emerald-600/90 hover:bg-emerald-500 text-white text-[11px] font-semibold transition-colors shrink-0 cursor-pointer"
                >
                  {downloadingKey === key ? (
                    <Loader2 className="w-3 h-3 animate-spin" />
                  ) : isNative ? (
                    <Share2 className="w-3 h-3" />
                  ) : (
                    <Download className="w-3 h-3" />
                  )}
                  <span>{itemCount === 1 ? (isVideo ? 'Download MP4' : 'Download Image') : 'Save'}</span>
                </a>
              </div>
            </div>
          );
        })}
      </div>

      {/* Reset Button */}
      <div className="pt-1 flex justify-center">
        <button
          type="button"
          onClick={onReset}
          className="w-full py-2.5 px-4 rounded-xl border border-slate-700/80 hover:border-slate-600 bg-slate-900/60 hover:bg-slate-800 text-slate-300 text-xs font-medium transition-colors cursor-pointer"
        >
          Download Another Link
        </button>
      </div>

      {/* Lightbox Modal */}
      {activeLightboxItem && (
        <div
          className="fixed inset-0 z-50 bg-black/90 backdrop-blur-sm flex items-center justify-center p-4"
          onClick={() => setLightboxIndex(null)}
        >
          <button
            type="button"
            onClick={() => setLightboxIndex(null)}
            className="absolute top-4 right-4 p-2 rounded-full bg-slate-800/80 hover:bg-slate-700 text-white cursor-pointer"
            aria-label="Close preview"
          >
            <X className="w-5 h-5" />
          </button>

          {itemCount > 1 && (
            <>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  setLightboxIndex((prev) => (prev - 1 + itemCount) % itemCount);
                }}
                className="absolute left-4 p-2.5 rounded-full bg-slate-800/80 hover:bg-slate-700 text-white cursor-pointer"
                aria-label="Previous item"
              >
                <ChevronLeft className="w-5 h-5" />
              </button>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  setLightboxIndex((prev) => (prev + 1) % itemCount);
                }}
                className="absolute right-4 p-2.5 rounded-full bg-slate-800/80 hover:bg-slate-700 text-white cursor-pointer"
                aria-label="Next item"
              >
                <ChevronRight className="w-5 h-5" />
              </button>
            </>
          )}

          <div
            className="max-w-4xl max-h-[85vh] flex flex-col items-center gap-3"
            onClick={(e) => e.stopPropagation()}
          >
            {activeLightboxItem.media_type === 'video' ? (
              <video
                src={getItemDownloadUrl(jobId, activeLightboxItem.index, true)}
                controls
                autoPlay
                className="max-h-[75vh] max-w-full rounded-xl"
              />
            ) : (
              <img
                src={getItemDownloadUrl(jobId, activeLightboxItem.index, true)}
                alt={activeLightboxItem.filename}
                className="max-h-[75vh] max-w-full rounded-xl object-contain"
              />
            )}
            <div className="flex items-center gap-3">
              <span className="text-xs text-slate-300 font-medium">
                {activeLightboxItem.index} / {itemCount}
                {activeLightboxItem.file_size ? ` · ${activeLightboxItem.file_size}` : ''}
              </span>
              <a
                href={getItemDownloadUrl(jobId, activeLightboxItem.index, false)}
                download={activeLightboxItem.filename}
                onClick={(e) =>
                  handleDownloadClick(
                    e,
                    getItemDownloadUrl(jobId, activeLightboxItem.index, false),
                    activeLightboxItem.filename,
                    `lb-${activeLightboxItem.index}`
                  )
                }
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold cursor-pointer"
              >
                <Download className="w-3.5 h-3.5" />
                Download
              </a>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
