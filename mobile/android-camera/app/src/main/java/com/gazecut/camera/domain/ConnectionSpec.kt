package com.gazecut.camera.domain

class ConnectionSpec private constructor(
    val profile: VideoProfile,
) : AutoCloseable {
    private var closed = false

    internal fun <T> withDevelopmentEndpoint(operation: (address: String, port: Int) -> T): T {
        check(!closed) { "The camera connection is already closed" }
        return operation(DEVELOPMENT_LOOPBACK_ADDRESS, DEVELOPMENT_LOOPBACK_PORT)
    }

    override fun close() {
        closed = true
    }

    override fun toString(): String =
        "ConnectionSpec(profileId=${profile.id}, endpoint=development-loopback)"

    companion object {
        const val DEVELOPMENT_LOOPBACK_PORT = 41_931
        private const val DEVELOPMENT_LOOPBACK_ADDRESS = "127.0.0.1"

        fun development(profileId: String): ValidationResult {
            val profile = VideoProfile.fromId(profileId)
                ?: return ValidationResult.Invalid(ConnectionSpecError.UNSUPPORTED_PROFILE)
            return ValidationResult.Valid(ConnectionSpec(profile))
        }
    }
}

enum class ConnectionSpecError {
    UNSUPPORTED_PROFILE,
}

sealed interface ValidationResult {
    data class Valid(val connectionSpec: ConnectionSpec) : ValidationResult

    data class Invalid(val error: ConnectionSpecError) : ValidationResult
}
