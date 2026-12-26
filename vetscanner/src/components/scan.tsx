"use client"

import { useState, useEffect, useRef } from "react"

import { Button } from "@/components/ui/button"
import { Field, Page, PageHeader, Panel } from "@/components/layout/page"
import type { Patient } from "@/types/patient"
import {
    Combobox,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxInput,
    ComboboxItem,
    ComboboxList,
} from "@/components/ui/combobox"

import { useScanContext } from "@/context/scan_content"

type ScanStatus = "idle" | "uploading" | "processing" | "done" | "error"

const ACCEPT_FILETYPE = [".svs", ".tiff", ".tif", ".ndpi"]
const MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024 * 1024 // 5GB ceiling, adjust as needed

// Cloudflare blocks requests over 100 MB, so the slide is sent in 50 MB pieces
const CHUNK_SIZE = 50 * 1024 * 1024
const POLL_INTERVAL_MS = 5000
const API_URL = process.env.NEXT_PUBLIC_API_URL

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

const apiPost = async (path: string, body: FormData, signal: AbortSignal) => {
    const res = await fetch(`${API_URL}${path}`, { method: "POST", body, credentials: "include", signal })
    if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        throw new Error(data.detail || `Request failed (status ${res.status})`)
    }
    return res.json()
}

// Retry a piece a few times so one bad moment doesn't fail the whole upload
const sendChunk = async (uploadId: string, chunk: Blob, offset: number, signal: AbortSignal) => {
    for (let attempt = 1; ; attempt++) {
        const form = new FormData()
        form.append("offset", offset.toString())
        form.append("chunk", chunk)
        try {
            return await apiPost(`/scan/upload/${uploadId}/chunk`, form, signal)
        } catch (err) {
            if (signal.aborted || attempt >= 3) throw err
            await sleep(2000)
        }
    }
}

// Wait until the background scan finishes
const waitForScan = async (scanId: string, signal: AbortSignal) => {
    while (true) {
        await sleep(POLL_INTERVAL_MS)
        if (signal.aborted) return
        try {
            const res = await fetch(`${API_URL}/scan/${scanId}/status`, { credentials: "include", signal })
            if (res.status === 401 || res.status === 404) {
                throw new Error("Lost track of the scan. Check History for the result.")
            }
            if (!res.ok) continue
            const data = await res.json()
            if (data.status === "completed") return
            if (data.status === "failed") {
                throw new Error(data.error ? `Scan failed: ${data.error}` : "Scan failed. Please try again.")
            }
        } catch (err) {
            if (err instanceof TypeError) continue // brief network blip, keep checking
            throw err
        }
    }
}

const downloadReport = async (scanId: string, signal: AbortSignal) => {
    const res = await fetch(`${API_URL}/scan/${scanId}/report`, { credentials: "include", signal })
    if (!res.ok) throw new Error(`Could not download the report (status ${res.status}). Check History.`)
    const blob = await res.blob()

    const disposition = res.headers.get("Content-Disposition") || ""
    // Prefer the UTF-8 name (supports Thai), fall back to the plain one
    const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/)
    const plainMatch = disposition.match(/filename="([^"]+)"/)
    const filename = utf8Match
        ? decodeURIComponent(utf8Match[1])
        : plainMatch ? plainMatch[1] : `vetscanner_report_${Date.now()}.pdf`

    // trigger the browser to download automatically
    const downloadUrl = window.URL.createObjectURL(blob)
    const link = document.createElement("a")
    link.href = downloadUrl
    link.download = filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(downloadUrl)

    return filename
}

export default function ScanPage() {
    const [patients, setPatients] = useState<Patient[]>([])
    const [selectedPatientId, setSelectedPatientId] = useState<string | null>(null)
    const [loadingPatients, setLoadingPatients] = useState(false)

    const [file, setFile] = useState<File | null>(null)
    const [status, setStatus] = useState<ScanStatus>("idle")
    const [progress, setProgress] = useState(0)
    const [errorMessage, setErrorMessage] = useState("")
    const [result, setResult] = useState<{ filename: string } | null>(null)

    const fileInputRef = useRef<HTMLInputElement>(null)
    const abortRef = useRef<AbortController | null>(null)

    const { setIsScanning } = useScanContext()

    const fetch_patients = async () => {
        setLoadingPatients(true)
        try {
            const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL}/patients`, {
                credentials: "include"
            })
            const data = await res.json()
            setPatients(data)
        } catch (err) {
            alert("Error while fetching patients")
        } finally {
            setLoadingPatients(false)
        }
    }

    useEffect(() => {
        fetch_patients()
    }, [])

    // Clear the navigation block if the user leaves this page some other way
    useEffect(() => {
        return () => setIsScanning(false)
    }, [])

    // Display only the patient name without exposing the internal ID
    const patientLabel = (p: Patient) => p.name

    const validateFile = (selected: File): string | null => {
        const lowerName = selected.name.toLowerCase()
        const hasValidExtension = ACCEPT_FILETYPE.some((ext) => lowerName.endsWith(ext))
        if (!hasValidExtension) {
            return `Unsupported file type. Please upload a whole slide image (${ACCEPT_FILETYPE.join(", ")})`
        }
        if (selected.size > MAX_FILE_SIZE_BYTES) {
            return "File is too large. Maximum size is 5GB"
        }
        return null
    }

    const handleFileSelect = (selected: File | null) => {
        if (!selected) return
        const validationError = validateFile(selected)
        if (validationError) {
            // Stay on the upload box and show the error, so the user can pick again
            setErrorMessage(validationError)
            setFile(null)
            setStatus("idle")
            if (fileInputRef.current) fileInputRef.current.value = ""
            return
        }
        setErrorMessage("")
        setFile(selected)
        setStatus("idle")
        setResult(null)
    }

    const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
        e.preventDefault()
        const dropped = e.dataTransfer.files?.[0] ?? null
        handleFileSelect(dropped)
    }

    const handleDragOver = (e: React.DragEvent<HTMLDivElement>) => {
        e.preventDefault()
    }

    const formatFileSize = (bytes: number): string => {
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
        if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
        return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
    }

    const handle_bt = async () => {
        if (!selectedPatientId) {
            alert("Please select a patient first")
            return
        }
        if (!file) {
            alert("Please choose a slide file first")
            return
        }

        const controller = new AbortController()
        abortRef.current = controller
        const { signal } = controller

        setStatus("uploading")
        setProgress(0)
        setErrorMessage("")
        setIsScanning(true)

        try {
            // 1. Start an upload
            const startForm = new FormData()
            startForm.append("patient_id", selectedPatientId)
            startForm.append("filename", file.name)
            const { upload_id } = await apiPost("/scan/upload/start", startForm, signal)

            // 2. Send the slide piece by piece
            for (let offset = 0; offset < file.size; offset += CHUNK_SIZE) {
                await sendChunk(upload_id, file.slice(offset, offset + CHUNK_SIZE), offset, signal)
                setProgress(Math.round((Math.min(offset + CHUNK_SIZE, file.size) / file.size) * 100))
            }

            // 3. Start the scan, then wait for it
            setStatus("processing")
            const { scan_id } = await apiPost(`/scan/upload/${upload_id}/finish`, new FormData(), signal)
            await waitForScan(scan_id, signal)
            if (signal.aborted) return

            // 4. Download the report
            const filename = await downloadReport(scan_id, signal)
            setResult({ filename })
            setStatus("done")
        } catch (err) {
            if (signal.aborted) return
            const message = err instanceof TypeError
                ? "Network error. Check your connection and try again."
                : (err as Error).message
            setErrorMessage(message)
            setStatus("error")
        } finally {
            setIsScanning(false)
        }
    }

    const handleCancel = () => {
        abortRef.current?.abort()
        setStatus("idle")
        setProgress(0)
        setIsScanning(false)
    }

    const handleReset = () => {
        setFile(null)
        setStatus("idle")
        setProgress(0)
        setErrorMessage("")
        setResult(null)
        setIsScanning(false)
        if (fileInputRef.current) fileInputRef.current.value = ""
    }

    return (
        <Page>
            <PageHeader title="Scanner" description="Upload a whole slide image to get a tumor report" />

            <Panel>
                <div className="flex flex-col gap-4">
                    <Field label="Patient" className="w-full sm:w-72">
                        <Combobox
                            items={patients}
                            itemToStringLabel={patientLabel}
                            onValueChange={(val: Patient | null) => {
                                setSelectedPatientId(val ? val.id : null)
                            }}
                        >
                            <ComboboxInput placeholder={loadingPatients ? "Loading patients..." : "Select a patient"} />
                            <ComboboxContent>
                                <ComboboxEmpty>No patients found.</ComboboxEmpty>
                                <ComboboxList>
                                    {(item: Patient) => (
                                        <ComboboxItem key={item.id} value={item}>
                                            {patientLabel(item)}
                                        </ComboboxItem>
                                    )}
                                </ComboboxList>
                            </ComboboxContent>
                        </Combobox>
                    </Field>

                    {status === "idle" && !file && (
                        <div
                            onDrop={handleDrop}
                            onDragOver={handleDragOver}
                            onClick={() => fileInputRef.current?.click()}
                            className="flex flex-col items-center justify-center h-62 bg-gray-100 rounded-lg border-2 border-dashed cursor-pointer hover:bg-gray-200 transition"
                        >
                            <p className="font-bold text-gray-500">Upload files</p>
                            <p className="text-gray-400 text-[12px] mt-2">
                                Accepted: {ACCEPT_FILETYPE.join(", ")} — up to 5GB
                            </p>
                            <input
                                ref={fileInputRef}
                                type="file"
                                accept={ACCEPT_FILETYPE.join(",")}
                                className="hidden"
                                onChange={(e) => handleFileSelect(e.target.files?.[0] ?? null)}
                            />
                        </div>
                    )}

                    {file && status !== "done" && (
                        <div className="flex flex-col h-62 bg-gray-100 rounded-lg border-2 border-dashed p-6 justify-center">
                            <div className="flex justify-between items-start mb-4">
                                <div>
                                    <p className="font-bold break-all">{file.name}</p>
                                    <p className="text-gray-500 text-[13px] mt-1">{formatFileSize(file.size)}</p>
                                </div>
                                {status === "idle" && (
                                    <button
                                        onClick={handleReset}
                                        className="text-gray-500 hover:text-black text-[13px]"
                                    >
                                        Remove
                                    </button>
                                )}
                            </div>

                            {status === "uploading" && (
                                <div>
                                    <div className="w-full bg-gray-300 rounded-full h-3 overflow-hidden">
                                        <div
                                            className="bg-[#B1BB1E] h-3 transition-all duration-150"
                                            style={{ width: `${progress}%` }}
                                        />
                                    </div>
                                    <div className="flex justify-between mt-2">
                                        <p className="text-gray-500 text-[13px]">Uploading... {progress}%</p>
                                        <button
                                            onClick={handleCancel}
                                            className="text-gray-500 hover:text-black text-[13px]"
                                        >
                                            Cancel
                                        </button>
                                    </div>
                                </div>
                            )}

                            {status === "processing" && (
                                <div className="flex items-center justify-center py-2">
                                    <div className="animate-spin h-5 w-5 border-2 border-[#B1BB1E] border-t-transparent rounded-full mr-3" />
                                    <p className="text-gray-600 text-[14px]">
                                        Analyzing slide - this can take a few minutes...
                                    </p>
                                </div>
                            )}

                            {status === "error" && (
                                <div>
                                    <p className="text-red-500 text-[14px] mb-3">{errorMessage}</p>
                                    <button
                                        onClick={handleReset}
                                        className="w-full bg-transparent border border-[#B1BB1E] text-[#7c8312] text-[14px] rounded-md py-2"
                                    >
                                        Try again
                                    </button>
                                </div>
                            )}
                        </div>
                    )}

                    {status === "done" && result && (
                        <div className="flex flex-col items-center justify-center h-62 bg-gray-100 rounded-lg border-2 border-dashed p-6">
                            <p className="font-bold mb-2">Scan complete</p>
                            <p className="text-gray-600 text-[13px] text-center">
                                Your report has downloaded automatically: <br />
                                <span className="font-mono break-all">{result.filename}</span>
                            </p>
                        </div>
                    )}

                    {status === "idle" && !file && errorMessage && (
                        <p className="text-red-500 text-[13px]">{errorMessage}</p>
                    )}

                    <div className="flex justify-end">
                        {status === "done" ? (
                            <Button onClick={handleReset}>Scan another</Button>
                        ) : (
                            <Button
                                onClick={handle_bt}
                                disabled={status === "uploading" || status === "processing"}
                            >
                                Submit
                            </Button>
                        )}
                    </div>
                </div>
            </Panel>
        </Page>
    )
}